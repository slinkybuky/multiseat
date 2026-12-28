"""Apply only to the pinned, checksum-verified upstream source tree."""
from pathlib import Path
import shutil

root = Path("src/backends/drm")
shutil.copyfile(Path(__file__).with_name("lease.inc"), root / "lease.inc")


def edit(path, old, new):
    text = path.read_text()
    if text.count(old) != 1:
        raise SystemExit(f"Unexpected KWin source in {path}: {old}")
    path.write_text(text.replace(old, new))


backend = root / "drm_backend.cpp"
edit(root / "drm_backend.h", "    void handleUdevEvent();",
     "    void listenForSeats();\n    void handleUdevEvent();")
edit(backend, '#include "drm_backend.h"', '''#include "drm_backend.h"
#include "drm_connector.h"
#include <sys/socket.h>
#include <sys/un.h>''')
edit(backend, 'class DrmAuthHandle\n', '''#include "lease.inc"

class DrmAuthHandle
''')
edit(backend, '        std::expected<int, Session::Error> fd = m_session->openRestricted(filePath);',
     '''        if (qEnvironmentVariableIsSet("MULTISEAT_LEASE")) {
            m_leased = true;
            m_fd = guestLease(qgetenv("MULTISEAT_LEASE"));
            return;
        }
        std::expected<int, Session::Error> fd = m_session->openRestricted(filePath);''')
edit(backend, '            m_session->closeRestricted(m_fd);',
     '''            if (m_leased) {
                ::close(m_fd);
            } else {
                m_session->closeRestricted(m_fd);
            }''')
edit(backend, '    int m_fd = -1;', '    bool m_leased = false;\n    int m_fd = -1;')
edit(backend, '    // setup udevMonitor', '''    if (m_session->seat() == QStringLiteral("seat0") && !qEnvironmentVariableIsSet("MULTISEAT_LEASE")) {
        listenForSeats();
    }
    // setup udevMonitor''')
edit(backend, '    m_outputs.removeOne(o);', '''    if (!m_outputs.removeOne(o)) {
        return;
    }''')
edit(backend, '            if (output->isNonDesktop()) {',
     '            if (output->isNonDesktop() || output->lease()) {')
# Guests have a lease only. Never open the unleased primary node for GBM.
device = Path("src/core/drmdevice.cpp")
edit(device, '    FileDescriptor fd(::open(path.toLocal8Bit(), O_RDWR | O_CLOEXEC));\n    if (!fd.isValid()) {\n        qCWarning(KWIN_CORE, "Failed to open drm node %s: %s", qPrintable(path), strerror(errno));',
     '''    const bool leased = authenticatedFd >= 0 && qEnvironmentVariableIsSet("MULTISEAT_LEASE");
    FileDescriptor fd(leased ? fcntl(authenticatedFd, F_DUPFD_CLOEXEC, 0) : ::open(path.toLocal8Bit(), O_RDWR | O_CLOEXEC));
    if (!fd.isValid()) {
        qCWarning(KWIN_CORE, "Failed to open drm node %s: %s", qPrintable(path), strerror(errno));''')
edit(device, '    if (authenticatedFd != -1) {', '    if (!leased && authenticatedFd != -1) {')

# A lessee cannot sublease. Advertising wp_drm_lease_device_v1 causes
# Xwayland to bind it and KWin to send an invalid primary-node fd.
edit(Path("src/wayland_server.cpp"),
     '        m_leaseManager = new DrmLeaseManagerV1(backend, m_display, m_display);',
     '''        if (!qEnvironmentVariableIsSet("MULTISEAT_LEASE")) {
            m_leaseManager = new DrmLeaseManagerV1(backend, m_display, m_display);
        }''')

# KDE helpers may use lib, libexec or a multiarch libexec directory.
helpers = [Path("/usr/lib"), Path("/usr/libexec"), Path("/usr/lib64/libexec"),
           *Path("/usr/lib").glob("*/libexec"), *Path("/usr/lib").glob("*/libexec/kf6"),
           Path("/usr/libexec/kf6")]
helper = next((d / "plasma-setup-xwayland" for d in helpers if (d / "plasma-setup-xwayland").is_file()), None)
if helper:
    for file in ("src/main.cpp", "src/xwayland/xwayland.cpp"):
        edit(Path(file), 'QString(LIBEXEC_DIR) + QStringLiteral("/plasma-setup-xwayland")',
             f'QStringLiteral("{helper}")')
