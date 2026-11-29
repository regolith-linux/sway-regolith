/*
 * Test client for launch workspace placement.
 *
 *   launch-client token
 *       Prints a new xdg-activation token issued by the compositor.
 *
 *   launch-client windows TITLE COUNT DELAY INTERVAL [COMMAND...]
 *       Waits DELAY seconds, then maps COUNT xdg-shell toplevels titled
 *       TITLE-1 ... TITLE-COUNT, INTERVAL seconds apart, then starts
 *       COMMAND (if any) as a child process and keeps running.
 *       If XDG_ACTIVATION_TOKEN is set, the token is presented for the
 *       first window before it is mapped (LAUNCH_TOKEN=all: for every
 *       window), as toolkits do for startup notification. The child
 *       doesn't inherit the token.
 */
#define _GNU_SOURCE
#include <poll.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-activation-v1-client-protocol.h"
#include "xdg-shell-client-protocol.h"

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm_base;
static struct xdg_activation_v1 *activation;

struct window {
	struct wl_surface *surface;
	struct xdg_surface *xdg_surface;
	struct xdg_toplevel *toplevel;
	int width, height;
};

static void die(const char *msg) {
	fprintf(stderr, "launch-client: %s\n", msg);
	exit(1);
}

static void handle_global(void *data, struct wl_registry *registry,
		uint32_t name, const char *interface, uint32_t version) {
	if (strcmp(interface, wl_compositor_interface.name) == 0) {
		compositor = wl_registry_bind(registry, name, &wl_compositor_interface, 4);
	} else if (strcmp(interface, wl_shm_interface.name) == 0) {
		shm = wl_registry_bind(registry, name, &wl_shm_interface, 1);
	} else if (strcmp(interface, xdg_wm_base_interface.name) == 0) {
		wm_base = wl_registry_bind(registry, name, &xdg_wm_base_interface, 1);
	} else if (strcmp(interface, xdg_activation_v1_interface.name) == 0) {
		activation = wl_registry_bind(registry, name,
			&xdg_activation_v1_interface, 1);
	}
}

static void handle_global_remove(void *data, struct wl_registry *registry,
		uint32_t name) {
}

static const struct wl_registry_listener registry_listener = {
	.global = handle_global,
	.global_remove = handle_global_remove,
};

static void handle_ping(void *data, struct xdg_wm_base *base, uint32_t serial) {
	xdg_wm_base_pong(base, serial);
}

static const struct xdg_wm_base_listener wm_base_listener = {
	.ping = handle_ping,
};

static void handle_buffer_release(void *data, struct wl_buffer *buffer) {
	wl_buffer_destroy(buffer);
}

static const struct wl_buffer_listener buffer_listener = {
	.release = handle_buffer_release,
};

static void handle_surface_configure(void *data,
		struct xdg_surface *xdg_surface, uint32_t serial) {
	struct window *win = data;
	xdg_surface_ack_configure(xdg_surface, serial);

	size_t stride = (size_t)win->width * 4, size = stride * win->height;
	int fd = memfd_create("launch-client", MFD_CLOEXEC);
	if (fd < 0 || ftruncate(fd, size) != 0) {
		die("cannot allocate a buffer");
	}
	void *pixels = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (pixels == MAP_FAILED) {
		die("cannot map a buffer");
	}
	memset(pixels, 0x80, size);
	munmap(pixels, size);
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, size);
	struct wl_buffer *buffer = wl_shm_pool_create_buffer(pool, 0,
		win->width, win->height, stride, WL_SHM_FORMAT_XRGB8888);
	wl_buffer_add_listener(buffer, &buffer_listener, NULL);
	wl_shm_pool_destroy(pool);
	close(fd);

	wl_surface_attach(win->surface, buffer, 0, 0);
	wl_surface_damage(win->surface, 0, 0, win->width, win->height);
	wl_surface_commit(win->surface);
}

static const struct xdg_surface_listener surface_listener = {
	.configure = handle_surface_configure,
};

static void handle_toplevel_configure(void *data,
		struct xdg_toplevel *toplevel, int32_t width, int32_t height,
		struct wl_array *states) {
	struct window *win = data;
	if (width > 0) {
		win->width = width;
	}
	if (height > 0) {
		win->height = height;
	}
}

static void handle_toplevel_close(void *data, struct xdg_toplevel *toplevel) {
}

static const struct xdg_toplevel_listener toplevel_listener = {
	.configure = handle_toplevel_configure,
	.close = handle_toplevel_close,
};

static void open_window(const char *title, const char *token) {
	struct window *win = calloc(1, sizeof(*win));
	if (win == NULL) {
		die("out of memory");
	}
	win->width = 200;
	win->height = 150;
	win->surface = wl_compositor_create_surface(compositor);
	win->xdg_surface = xdg_wm_base_get_xdg_surface(wm_base, win->surface);
	xdg_surface_add_listener(win->xdg_surface, &surface_listener, win);
	win->toplevel = xdg_surface_get_toplevel(win->xdg_surface);
	xdg_toplevel_add_listener(win->toplevel, &toplevel_listener, win);
	xdg_toplevel_set_title(win->toplevel, title);
	xdg_toplevel_set_app_id(win->toplevel, "launch-client");
	if (token != NULL) {
		// Startup notification: the token is presented before the first
		// buffer is attached
		xdg_activation_v1_activate(activation, token, win->surface);
	}
	wl_surface_commit(win->surface);
	wl_display_flush(display);
}

static double now(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec + ts.tv_nsec / 1e9;
}

// Dispatches Wayland events until the given point in time (or forever)
static void dispatch_until(double deadline) {
	while (deadline < 0 || now() < deadline) {
		while (wl_display_prepare_read(display) != 0) {
			if (wl_display_dispatch_pending(display) < 0) {
				die("dispatch failed");
			}
		}
		if (wl_display_flush(display) < 0) {
			wl_display_cancel_read(display);
			die("flush failed");
		}
		int timeout = -1;
		if (deadline >= 0) {
			timeout = (int)((deadline - now()) * 1000) + 1;
			if (timeout < 0) {
				timeout = 0;
			}
		}
		struct pollfd pfd = { .fd = wl_display_get_fd(display), .events = POLLIN };
		if (poll(&pfd, 1, timeout) > 0) {
			if (wl_display_read_events(display) < 0) {
				die("lost the compositor");
			}
		} else {
			wl_display_cancel_read(display);
		}
		if (wl_display_dispatch_pending(display) < 0) {
			die("dispatch failed");
		}
	}
}

static void handle_token_done(void *data, struct xdg_activation_token_v1 *token,
		const char *name) {
	*(char **)data = strdup(name);
}

static const struct xdg_activation_token_v1_listener token_listener = {
	.done = handle_token_done,
};

int main(int argc, char *argv[]) {
	display = wl_display_connect(NULL);
	if (display == NULL) {
		die("cannot connect to the compositor");
	}
	struct wl_registry *registry = wl_display_get_registry(display);
	wl_registry_add_listener(registry, &registry_listener, NULL);
	wl_display_roundtrip(display);
	if (!compositor || !shm || !wm_base || !activation) {
		die("missing globals");
	}
	xdg_wm_base_add_listener(wm_base, &wm_base_listener, NULL);

	if (argc == 2 && strcmp(argv[1], "token") == 0) {
		char *name = NULL;
		struct xdg_activation_token_v1 *token =
			xdg_activation_v1_get_activation_token(activation);
		xdg_activation_token_v1_add_listener(token, &token_listener, &name);
		xdg_activation_token_v1_commit(token);
		while (name == NULL && wl_display_dispatch(display) >= 0) {
			// wait for the token
		}
		if (name == NULL) {
			die("no token");
		}
		printf("%s\n", name);
		return 0;
	}

	if (argc < 6 || strcmp(argv[1], "windows") != 0) {
		fprintf(stderr, "usage: %s token | "
			"windows TITLE COUNT DELAY INTERVAL [COMMAND...]\n", argv[0]);
		return 2;
	}
	const char *title = argv[2];
	int count = atoi(argv[3]);
	double delay = atof(argv[4]), interval = atof(argv[5]);
	const char *token = getenv("XDG_ACTIVATION_TOKEN");
	const char *mode = getenv("LAUNCH_TOKEN");
	bool token_for_all = mode != NULL && strcmp(mode, "all") == 0;

	double start = now();
	for (int i = 0; i < count; i++) {
		dispatch_until(start + delay + i * interval);
		char name[256];
		snprintf(name, sizeof(name), "%s-%d", title, i + 1);
		open_window(name, (i == 0 || token_for_all) ? token : NULL);
	}
	if (argc > 6) {
		wl_display_roundtrip(display);
		pid_t child = fork();
		if (child < 0) {
			die("fork failed");
		} else if (child == 0) {
			close(wl_display_get_fd(display));
			unsetenv("XDG_ACTIVATION_TOKEN");
			unsetenv("DESKTOP_STARTUP_ID");
			execvp(argv[6], &argv[6]);
			_exit(127);
		}
	}
	dispatch_until(-1);
	return 0;
}
