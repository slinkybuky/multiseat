// SPDX-License-Identifier: GPL-2.0-or-later
// Included inside namespace KWin in drm_backend.cpp.
static bool peerIsRoot(int fd)
{
    ucred peer{};
    socklen_t length = sizeof(peer);
    return getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &length) == 0 && peer.uid == 0;
}

static int leaseSocket(const QByteArray &name, bool server)
{
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    if (name.size() >= qsizetype(sizeof(addr.sun_path))) {
        return -1;
    }
    memcpy(addr.sun_path + 1, name.constData(), name.size());
    const auto len = offsetof(sockaddr_un, sun_path) + 1 + name.size();
    FileDescriptor fd(socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | (server ? SOCK_NONBLOCK : 0), 0));
    if (!fd.isValid()) {
        return -1;
    }
    if (server) {
        if (::bind(fd.get(), reinterpret_cast<sockaddr *>(&addr), len) || ::listen(fd.get(), 4)) {
            return -1;
        }
    } else if (::connect(fd.get(), reinterpret_cast<sockaddr *>(&addr), len) || !peerIsRoot(fd.get())) {
        return -1;
    }
    return fd.take();
}

static int guestLease(const QByteArray &seat)
{
    FileDescriptor socketFd(leaseSocket("multiseat-guest-" + seat, false));
    if (!socketFd.isValid()) {
        return -1;
    }
    timeval timeout{5, 0};
    setsockopt(socketFd.get(), SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    char byte;
    iovec io{&byte, 1};
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))]{};
    msghdr msg{};
    msg.msg_iov = &io;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = sizeof(control);
    if (recvmsg(socketFd.get(), &msg, MSG_CMSG_CLOEXEC) != 1) {
        return -1;
    }
    auto *c = CMSG_FIRSTHDR(&msg);
    if (!c || c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS || c->cmsg_len != CMSG_LEN(sizeof(int))) {
        return -1;
    }
    int fd;
    memcpy(&fd, CMSG_DATA(c), sizeof(fd));
    return fd;
}

static bool sendLease(int channel, int fd)
{
    char byte = 'L';
    iovec io{&byte, 1};
    alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))]{};
    msghdr msg{};
    msg.msg_iov = &io;
    msg.msg_iovlen = 1;
    msg.msg_control = control;
    msg.msg_controllen = sizeof(control);
    auto *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(c), &fd, sizeof(fd));
    return sendmsg(channel, &msg, MSG_NOSIGNAL) == 1;
}

class SeatSocket : public QSocketNotifier
{
public:
    SeatSocket(int fd, QObject *parent)
        : QSocketNotifier(fd, QSocketNotifier::Read, parent)
        , holder(fd)
    {
    }
    ~SeatSocket() override { setEnabled(false); }
private:
    FileDescriptor holder;
};

void DrmBackend::listenForSeats()
{
    const int fd = leaseSocket("multiseat-kwin-" + QByteArray::number(getuid()), true);
    if (fd < 0) {
        return;
    }
    auto *listener = new SeatSocket(fd, this);
    connect(listener, &QSocketNotifier::activated, this, [this, fd] {
        FileDescriptor client(accept4(fd, nullptr, nullptr, SOCK_CLOEXEC | SOCK_NONBLOCK));
        if (!client.isValid() || !peerIsRoot(client.get())) {
            return;
        }
        const int channel = client.take();
        auto *watch = new SeatSocket(channel, this);
        connect(watch, &QSocketNotifier::activated, this, [this, watch, channel] {
            watch->setEnabled(false);
            char buf[256];
            const auto n = recv(channel, buf, sizeof(buf), 0);
            const auto fields = QByteArray(buf, std::max<ssize_t>(n, 0)).split(' ');
            if (fields.size() != 4 || n >= 256) {
                watch->deleteLater();
                return;
            }
            DrmOutput *target = nullptr;
            DrmGpu *owner = nullptr;
            DrmOutput *keep = nullptr;
            for (const auto &gpu : m_gpus) {
                for (auto *out : gpu->drmOutputs()) {
                    // A retarget probe runs before old guest services stop.
                    // Actual lease requests always require two enabled outputs.
                    const bool returning = fields[0] == "probe" && out->lease();
                    if (out->isNonDesktop() || (!returning && (!out->isEnabled() || out->lease() || !m_outputs.contains(out)))) {
                        continue;
                    }
                    if (out->name().toUtf8() == fields[2]) {
                        keep = out;
                    }
                    if (out->name().toUtf8() == fields[3] && gpu->drmDevice()->path().toUtf8() == fields[1]) {
                        target = out;
                        owner = gpu.get();
                    }
                }
            }
            if (!target || !keep || target == keep || !owner->atomicModeSetting()) {
                watch->deleteLater();
                return;
            }
            if (fields[0] == "probe") {
                send(channel, "Y", 1, MSG_NOSIGNAL);
                watch->deleteLater();
                return;
            }
            OutputConfiguration cfg;
            cfg.changeSet(target)->enabled = false;
            if (fields[0] != "lease" || !applyOutputChanges(cfg)) {
                watch->deleteLater();
                return;
            }
            // Remove from the desktop inventory before allocating the lease.
            // Re-querying the original inventory restores its saved layout.
            removeOutput(target);
            const auto lease = std::make_shared<std::unique_ptr<DrmLease>>();
            const auto ended = std::make_shared<bool>(false);
            const auto finish = [this, watch, lease, ended, target](bool restore) {
                if (std::exchange(*ended, true)) {
                    return;
                }
                watch->setEnabled(false);
                watch->deleteLater();
                lease->reset();
                if (restore) {
                    addOutput(target);
                    Q_EMIT outputsQueried();
                }
            };
            connect(owner, &DrmGpu::outputRemoved, watch, [target, finish](BackendOutput *out) {
                if (out == target) {
                    finish(false);
                }
            });
            connect(this, &DrmBackend::outputRemoved, watch, [keep, watch, finish](BackendOutput *out) {
                if (out == keep) {
                    QTimer::singleShot(0, watch, [finish] { finish(true); });
                }
            });
            watch->disconnect(this);
            connect(watch, &QSocketNotifier::activated, watch, [finish] { finish(true); });
            watch->setEnabled(true);
            Q_EMIT outputsQueried();
            // Let the host finish its disabling modeset before allocating a CRTC.
            QTimer::singleShot(350, watch, [watch, channel, owner, target, lease, ended, finish] {
                if (*ended) {
                    return;
                }
                *lease = owner->leaseOutputs({target});
                if (!*lease || !sendLease(channel, (*lease)->fd().get())) {
                    target->pipeline()->setEnable(false);
                    finish(true);
                    return;
                }
                QObject::connect(lease->get(), &DrmLease::revokeRequested, watch, [finish] {
                    finish(true);
                }, Qt::QueuedConnection);
            });
        });
    });
}
