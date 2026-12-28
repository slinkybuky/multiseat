#include <QtCore>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <fcntl.h>
#include <cassert>
#include <memory>
#include <utility>
class FileDescriptor {
    int value;

  public:
    FileDescriptor(int v) : value(v) {}
    ~FileDescriptor() {
        if (value >= 0)
            close(value);
    }
    bool isValid() { return value >= 0; }
    int get() { return value; }
    int take() { return std::exchange(value, -1); }
};
struct Connector {
    int connection = 1, encoder_id = 1, crtc_id = 1, mode_valid = 1;
    int id() { return encoder_id; }
};
constexpr int DRM_MODE_CONNECTED = 1;
Connector mainRoute, guestRoute;
Connector *drmModeGetConnectorCurrent(int, int id) { return id == 1 ? &mainRoute : &guestRoute; }
Connector *drmModeGetEncoder(int, int) { return &mainRoute; }
Connector *drmModeGetCrtc(int, int) { return &mainRoute; }
void drmModeFreeConnector(Connector *) {}
void drmModeFreeEncoder(Connector *) {}
void drmModeFreeCrtc(Connector *) {}
class DrmLease : public QObject {
    Q_OBJECT
  public:
    FileDescriptor file{open("/dev/null", O_RDONLY)};
    FileDescriptor &fd() { return file; }
  signals:
    void revokeRequested();
};
struct DrmOutput {
    QString label;
    Connector port;
    bool isNonDesktop() { return false; }
    bool lease() { return false; }
    bool isEnabled() { return true; }
    QString name() { return label; }
    Connector *connector() { return &port; }
    DrmOutput(QString n, int i) : label(n) { port.encoder_id = i; }
    DrmOutput *pipeline() { return this; }
    void setEnable(bool) {}
};
using BackendOutput = DrmOutput;
struct OutputConfiguration {
    bool enabled = true;
    DrmOutput *selected = nullptr;
    OutputConfiguration *changeSet(DrmOutput *o) {
        selected = o;
        return this;
    }
};
class DrmGpu : public QObject {
    Q_OBJECT
  public:
    DrmOutput keep{"DP-3", 1}, target{"HDMI-A-1", 2};
    int leases = 0;
    bool idle = false, pending = false;
    auto drmOutputs() { return QList<DrmOutput *>{&keep, &target}; }
    bool isIdle() { return idle; }
    bool needsModeset() { return pending; }
    bool atomicModeSetting() { return true; }
    int fd() { return -1; }
    DrmGpu *drmDevice() { return this; }
    QString path() { return "/dev/dri/card1"; }
    auto leaseOutputs(QList<DrmOutput *> list) {
        assert(list.size() == 1 && list[0] == &target);
        assert(idle && !pending && !guestRoute.encoder_id && mainRoute.mode_valid);
        leases++;
        return std::make_unique<DrmLease>();
    }
  signals:
    void outputRemoved(BackendOutput *);
};
class DrmBackend : public QObject {
    Q_OBJECT
  public:
    std::vector<std::unique_ptr<DrmGpu>> m_gpus;
    QList<DrmOutput *> m_outputs;
    int changes = 0, restores = 0;
    DrmBackend() {
        m_gpus.push_back(std::make_unique<DrmGpu>());
        m_outputs = m_gpus[0]->drmOutputs();
    }
    bool applyOutputChanges(OutputConfiguration &cfg) {
        assert(m_gpus[0]->idle && !m_gpus[0]->pending && mainRoute.mode_valid);
        assert(!cfg.enabled && cfg.selected == &m_gpus[0]->target);
        changes++;
        return true;
    }
    void removeOutput(DrmOutput *o) {
        m_outputs.removeOne(o);
        emit outputRemoved(o);
    }
    void addOutput(DrmOutput *o) {
        m_outputs.append(o);
        restores++;
    }
    void listenForSeats();
  signals:
    void outputRemoved(BackendOutput *);
    void outputsQueried();
};
#include "sim.inc"
#include "handoff.moc"
int main(int argc, char **argv) {
    QCoreApplication app(argc, argv);
    assert(argc == 2);
    DrmBackend backend;
    auto &gpu = *backend.m_gpus[0];
    QByteArray mode(argv[1]);
    backend.listenForSeats();
    int ch = leaseSocket("ms-test-" + QByteArray::number(getpid()), false);
    assert(ch >= 0);
    QByteArray message = "lease /dev/dri/card1 DP-3 HDMI-A-1";
    assert(send(ch, message.data(), message.size(), 0) == message.size());
    if (mode == "cancel") {
        close(ch);
        ch = -1;
    }
    QTimer::singleShot(100, [&] {
        assert(backend.changes == 0);
        gpu.idle = mode != "busy";
    });
    QTimer::singleShot(210, [&] {
        if (mode == "dark")
            mainRoute.mode_valid = 0;
        gpu.pending = true;
    });
    QTimer::singleShot(620, [&] {
        assert(!gpu.leases);
        gpu.pending = false;
    });
    QTimer::singleShot(750, [&] {
        assert(!gpu.leases);
        guestRoute.encoder_id = mode == "stuck";
    });
    QTimer::singleShot(mode == "normal" ? 1100 : 3100, [&] {
        assert(gpu.leases == (mode == "normal"));
        if (ch >= 0)
            close(ch);
    });
    QTimer::singleShot(mode == "normal" ? 1300 : 3400, [&] {
        assert(backend.restores == backend.changes);
        assert(backend.changes == (mode != "busy" && mode != "cancel"));
        assert(backend.m_outputs.size() == 2);
        qInfo() << mode << "passed";
        app.quit();
    });
    return app.exec();
}
