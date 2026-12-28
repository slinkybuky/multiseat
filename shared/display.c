// Present one guest's headless output on a named host Wayland output.
// Drop privileges before connecting to either compositor. Only pixels and
// fixed-size frame notifications cross between the two accounts.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <glob.h>
#include <grp.h>
#include <poll.h>
#include <signal.h>
#include <sys/prctl.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <systemd/sd-daemon.h>
#include <unistd.h>
#include <wayland-client.h>
#include "ext-image-capture-source.h"
#include "ext-image-copy-capture.h"
#include "layer.h"
#include "viewporter.h"

#define LIMIT (4096 * 2160 * 4)
static int channel, pixels;
static struct wl_display *display;
static struct wl_shm *shm;
static struct wl_output *output;
static uint32_t output_id, main_id;
static const char *main_output;
static unsigned output_count;
static const char *target;
static struct wl_compositor *compositor;
static struct wp_viewporter *viewporter;
static struct zwlr_layer_shell_v1 *shell;
static struct ext_output_image_capture_source_manager_v1 *sources;
static struct ext_image_copy_capture_manager_v1 *capture;
static struct { uint32_t w, h; } size;

static void fail(const char *message) {
    fprintf(stderr, "Shared display: %s\n", message);
    exit(1);
}

static void output_name(void *id, struct wl_output *out, const char *name) {
    if (main_output && !strcmp(main_output, name)) main_id = (uintptr_t)id;
    if (!strcmp(target, name)) {
        if (output && output != out) fail("ambiguous output name");
        output = out;
        output_id = (uintptr_t)id;
    }
}
static void geometry(void *p, struct wl_output *o, int x, int y, int w, int h,
                     int subpixel, const char *make, const char *model, int transform) {}
static void mode(void *p, struct wl_output *o, unsigned flags, int w, int h, int hz) {}
static void done(void *p, struct wl_output *o) {}
static void scale(void *p, struct wl_output *o, int n) {}
static void description(void *p, struct wl_output *o, const char *text) {}
static const struct wl_output_listener outputs = {geometry, mode, done, scale, output_name, description};

static void global(void *p, struct wl_registry *r, uint32_t id, const char *name, uint32_t v) {
#define BIND(var, type) if (!strcmp(name, #type)) var = wl_registry_bind(r, id, &type##_interface, 1)
    BIND(shm, wl_shm);
    BIND(compositor, wl_compositor);
    BIND(viewporter, wp_viewporter);
    BIND(shell, zwlr_layer_shell_v1);
    BIND(sources, ext_output_image_capture_source_manager_v1);
    BIND(capture, ext_image_copy_capture_manager_v1);
    if (!strcmp(name, "wl_output") && v >= 4) {
        output_count++;
        struct wl_output *out = wl_registry_bind(r, id, &wl_output_interface, 4);
        wl_output_add_listener(out, &outputs, (void *)(uintptr_t)id);
    }
}
static void removed(void *p, struct wl_registry *r, uint32_t id) {
    if (id == output_id || id == main_id) fail("selected monitor disconnected");
}
static const struct wl_registry_listener registry = {global, removed};

static void connect_display(const char *user, const char *monitor) {
    char path[128];
    if (!geteuid()) {
        unsetenv("WAYLAND_SOCKET");
        struct passwd *pw = getpwnam(user);
        if (!pw || !pw->pw_uid) fail("invalid display account");
        uid_t uid = pw->pw_uid;
        gid_t gid = pw->pw_gid;
        if (initgroups(user, gid) || setgid(gid) || setuid(uid)) fail("cannot switch display account");
        snprintf(path, sizeof(path), "/run/user/%u/wayland-[0-9]*", getuid());
        for (int i = 0; !display && i < 80; ++i) {
            glob_t sockets = {0};
            if (glob(path, 0, NULL, &sockets) == 0) {
                for (size_t j = 0; j < sockets.gl_pathc && !display; ++j) {
                    struct stat st;
                    const char *s = sockets.gl_pathv[j];
                    if (!lstat(s, &st) && S_ISSOCK(st.st_mode) && st.st_uid == getuid())
                        display = wl_display_connect(s);
                }
            }
            globfree(&sockets);
            if (!display) usleep(100000);
        }
    } else {
        // Standalone test against two disposable Wayland servers.
        display = wl_display_connect(user);
    }
    if (!display) fail("Wayland session unavailable");
    target = monitor;
    wl_registry_add_listener(wl_display_get_registry(display), &registry, NULL);
    if (wl_display_roundtrip(display) < 0 || wl_display_roundtrip(display) < 0 || !shm || !output) {
        fprintf(stderr, "Shared display: output %s unavailable\n", target);
        exit(1);
    }
}

static int storage(void) {
    int fd = memfd_create("multiseat-frame", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0 || ftruncate(fd, LIMIT) ||
        fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL))
        fail("cannot allocate frame");
    return fd;
}
static size_t frame_size(void) {
    if (!size.w || !size.h || size.w > 4096 || size.h > 2160) fail("invalid frame size");
    return size.w * size.h * 4;
}
static struct wl_buffer *buffer(int fd, unsigned format) {
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, frame_size());
    struct wl_buffer *buf = wl_shm_pool_create_buffer(pool, 0, size.w, size.h, size.w * 4, format);
    wl_shm_pool_destroy(pool);
    return buf;
}

typedef struct ext_image_copy_capture_session_v1 Session;
typedef struct ext_image_copy_capture_frame_v1 Frame;
static int format = -1, configured, complete;
static void dimensions(void *p, Session *s, unsigned w, unsigned h) {
    if (configured && (size.w != w || size.h != h)) fail("guest changed resolution");
    size.w = w; size.h = h;
}
static void shm_format(void *p, Session *s, unsigned f) {
    if (f == WL_SHM_FORMAT_XRGB8888 || (format < 0 && f == WL_SHM_FORMAT_ARGB8888)) format = f;
}
static void device(void *p, Session *s, struct wl_array *d) {}
static void modifier(void *p, Session *s, unsigned f, struct wl_array *m) {}
static void configured_session(void *p, Session *s) { configured = 1; }
static void stopped(void *p, Session *s) { fail("guest stopped"); }
static const struct ext_image_copy_capture_session_v1_listener session_events = {
    dimensions, shm_format, device, modifier, configured_session, stopped
};
static void transform(void *p, Frame *f, unsigned t) {}
static void damage(void *p, Frame *f, int x, int y, int w, int h) {}
static void timestamp(void *p, Frame *f, unsigned a, unsigned b, unsigned c) {}
static void ready(void *p, Frame *f) { complete = 1; }
static void failed(void *p, Frame *f, unsigned why) { fail("could not capture guest frame"); }
static const struct ext_image_copy_capture_frame_v1_listener frame_events = {
    transform, damage, timestamp, ready, failed
};
static void guest(void) {
    if (!sources || !capture) fail("guest compositor lacks image capture");
    struct ext_image_capture_source_v1 *source =
        ext_output_image_capture_source_manager_v1_create_source(sources, output);
    Session *s = ext_image_copy_capture_manager_v1_create_session(capture, source, 1);
    ext_image_copy_capture_session_v1_add_listener(s, &session_events, NULL);
    while (!configured) if (wl_display_dispatch(display) < 0) fail("guest disconnected");
    if (format < 0) fail("guest has no compatible pixel format");
    struct wl_buffer *buf = buffer(pixels, format);
    for (;;) {
        complete = 0;
        Frame *f = ext_image_copy_capture_session_v1_create_frame(s);
        ext_image_copy_capture_frame_v1_add_listener(f, &frame_events, NULL);
        ext_image_copy_capture_frame_v1_attach_buffer(f, buf);
        ext_image_copy_capture_frame_v1_damage_buffer(f, 0, 0, size.w, size.h);
        ext_image_copy_capture_frame_v1_capture(f);
        while (!complete) if (wl_display_dispatch(display) < 0) fail("guest disconnected");
        ext_image_copy_capture_frame_v1_destroy(f);
        char ack;
        if (write(channel, &size, sizeof(size)) != sizeof(size) || read(channel, &ack, 1) != 1) exit(0);
    }
}

struct slot { struct wl_buffer *buf; void *map; int busy; };
static struct slot slots[2];
static struct wl_surface *surface;
static struct wp_viewport *viewport;


static void configure_layer(void *p, struct zwlr_layer_surface_v1 *layer,
                            unsigned serial, unsigned w, unsigned h) {
    if (!w || !h) fail("monitor has no usable area");
    zwlr_layer_surface_v1_ack_configure(layer, serial);
    wp_viewport_set_destination(viewport, w, h);
    configured = 1;
}
static void closed(void *p, struct zwlr_layer_surface_v1 *layer) { exit(0); }
static const struct zwlr_layer_surface_v1_listener layer_events = {configure_layer, closed};
static void release(void *p, struct wl_buffer *buf) { ((struct slot *)p)->busy = 0; }
static const struct wl_buffer_listener buffer_events = {release};
static void presented(void *p, struct wl_callback *cb, unsigned t) {
    wl_callback_destroy(cb);

    sd_notify(1, "READY=1");
    fprintf(stderr, "Shared display: guest visible on %s\n", target);
}
static const struct wl_callback_listener presented_event = {presented};

static void check_host(void) {
    if (!shell || !viewporter || !compositor) fail("desktop needs layer-shell and viewporter");
    if (output_count < 2 || !main_id || main_id == output_id) fail("keep another monitor enabled for the main desktop");
}

static void host(void) {
    check_host();
    surface = wl_compositor_create_surface(compositor);
    viewport = wp_viewporter_get_viewport(viewporter, surface);
    struct zwlr_layer_surface_v1 *layer =
        zwlr_layer_shell_v1_get_layer_surface(shell, surface, output, 3, "multiseat");
    zwlr_layer_surface_v1_add_listener(layer, &layer_events, NULL);
    zwlr_layer_surface_v1_set_anchor(layer, 15); // all four edges
    zwlr_layer_surface_v1_set_exclusive_zone(layer, -1);
    zwlr_layer_surface_v1_set_keyboard_interactivity(layer, 0);
    wl_surface_commit(surface);
    while (!configured) if (wl_display_dispatch(display) < 0) fail("host disconnected");
    void *src = mmap(NULL, LIMIT, PROT_READ, MAP_SHARED, pixels, 0);
    if (src == MAP_FAILED) fail("cannot map guest frame");
    int first = 1;
    for (;;) {
        // Service host events even when the guest output is idle.
        while (wl_display_prepare_read(display)) {
            if (wl_display_dispatch_pending(display) < 0) fail("host disconnected");
        }
        if (wl_display_flush(display) < 0) fail("host display flush failed");
        struct slot *slot = slots[0].busy ? &slots[1] : &slots[0];
        struct pollfd fds[] = {{wl_display_get_fd(display), POLLIN, 0},
                               {channel, slot->busy ? 0 : POLLIN, 0}};
        if (poll(fds, 2, -1) < 0) fail("display poll failed");
        if (fds[0].revents) {
            if (wl_display_read_events(display) < 0) fail("host disconnected");
        } else wl_display_cancel_read(display);
        if (fds[1].revents & (POLLHUP | POLLERR)) fail("guest disconnected");
        if (!(fds[1].revents & POLLIN)) continue;
        typeof(size) next;
        if (read(channel, &next, sizeof(next)) != sizeof(next)) fail("missing guest frame");
        if (!first && (size.w != next.w || size.h != next.h)) fail("unexpected guest resize");
        size = next;
        if (!slot->buf) {
            int fd = storage();
            slot->map = mmap(NULL, frame_size(), PROT_WRITE, MAP_SHARED, fd, 0);
            if (slot->map == MAP_FAILED) fail("cannot map host buffer");
            slot->buf = buffer(fd, WL_SHM_FORMAT_XRGB8888);
            wl_buffer_add_listener(slot->buf, &buffer_events, slot);
            close(fd);
        }
        memcpy(slot->map, src, frame_size());
        slot->busy = 1;
        wl_surface_attach(surface, slot->buf, 0, 0);
        wl_surface_damage(surface, 0, 0, INT32_MAX, INT32_MAX);
        if (first) {
            wl_callback_add_listener(wl_surface_frame(surface), &presented_event, NULL);
            first = 0;
        }
        wl_surface_commit(surface);
        if (write(channel, "a", 1) != 1) fail("guest disconnected");
    }
}

int main(int argc, char **argv) {
    if (argc != 5) fail("expected main user, guest user, main output and guest output");
    main_output = argv[3];
    if (!strcmp(argv[1], "--probe")) {
        connect_display(argv[2], argv[4]);
        check_host();
        fprintf(stderr, "Shared display: %s available among %u outputs\n", target, output_count);
        wl_display_disconnect(display);
        return 0;
    }
    int pair[2];
    pixels = storage();
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, pair)) fail("socketpair failed");
    pid_t parent = getpid();
    pid_t child = fork();
    if (child < 0) fail("fork failed");
    if (!child) {
        unsetenv("NOTIFY_SOCKET");
        channel = pair[1];
        close(pair[0]);
        main_output = NULL;
        connect_display(argv[2], "HEADLESS-1");
        if (prctl(PR_SET_PDEATHSIG, SIGTERM) || getppid() != parent) return 1;
        guest();
    }
    channel = pair[0];
    close(pair[1]);
    connect_display(argv[1], argv[4]);
    host();
}
