/*
 * Persistent virtual pointer and keyboard for the swaybar-tray-menu-keyboard
 * autopkgtest. Unlike wtype or wlrctl, the devices live until "quit", so the
 * seat keeps its pointer and keyboard capabilities for the whole test.
 *
 * The keyboard uses the US layout. Commands on stdin, one per line, each
 * answered with "OK" (or "ERR"):
 *   move X Y W H      absolute pointer motion within a W x H output layout
 *   button CODE 1|0   pointer button press or release (272 left, 273 right)
 *   key KEYSYM 1|0    press or release the key that yields KEYSYM (an xkb
 *                     keysym name, such as Down, Return, c or Control_L)
 *   quit
 */
#define _POSIX_C_SOURCE 200809L
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>
#include "virtual-keyboard-unstable-v1-client-protocol.h"
#include "wlr-virtual-pointer-unstable-v1-client-protocol.h"

static struct wl_seat *seat;
static struct zwlr_virtual_pointer_manager_v1 *pointer_manager;
static struct zwp_virtual_keyboard_manager_v1 *keyboard_manager;

static void registry_global(void *data, struct wl_registry *registry,
		uint32_t name, const char *interface, uint32_t version) {
	if (strcmp(interface, wl_seat_interface.name) == 0 && !seat) {
		seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
	} else if (strcmp(interface,
			zwlr_virtual_pointer_manager_v1_interface.name) == 0) {
		pointer_manager = wl_registry_bind(registry, name,
				&zwlr_virtual_pointer_manager_v1_interface, 1);
	} else if (strcmp(interface,
			zwp_virtual_keyboard_manager_v1_interface.name) == 0) {
		keyboard_manager = wl_registry_bind(registry, name,
				&zwp_virtual_keyboard_manager_v1_interface, 1);
	}
}

static void registry_global_remove(void *data, struct wl_registry *registry,
		uint32_t name) {
}

static const struct wl_registry_listener registry_listener = {
	.global = registry_global,
	.global_remove = registry_global_remove,
};

static uint32_t now_ms(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

// The keycode whose first or second level yields sym, 0 if none
static xkb_keycode_t find_keycode(struct xkb_keymap *keymap,
		xkb_keysym_t sym) {
	for (xkb_keycode_t code = xkb_keymap_min_keycode(keymap);
			code <= xkb_keymap_max_keycode(keymap); ++code) {
		for (xkb_level_index_t level = 0; level < 2; ++level) {
			const xkb_keysym_t *syms;
			int n = xkb_keymap_key_get_syms_by_level(keymap, code, 0, level,
					&syms);
			for (int i = 0; i < n; ++i) {
				if (syms[i] == sym) {
					return code;
				}
			}
		}
	}
	return 0;
}

// Passes the keymap in a temporary file, which the caller closes once the
// request has been sent
static FILE *send_keymap(struct zwp_virtual_keyboard_v1 *keyboard,
		struct xkb_keymap *keymap) {
	char *text = xkb_keymap_get_as_string(keymap, XKB_KEYMAP_FORMAT_TEXT_V1);
	if (!text) {
		return NULL;
	}
	size_t size = strlen(text) + 1;
	FILE *file = tmpfile();
	if (!file || fwrite(text, 1, size, file) != size || fflush(file) != 0) {
		if (file) {
			fclose(file);
		}
		free(text);
		return NULL;
	}
	free(text);
	zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1,
			fileno(file), size);
	return file;
}

int main(void) {
	struct wl_display *display = wl_display_connect(NULL);
	if (!display) {
		fprintf(stderr, "vinput: cannot connect to the Wayland display\n");
		return 1;
	}
	struct wl_registry *registry = wl_display_get_registry(display);
	wl_registry_add_listener(registry, &registry_listener, NULL);
	wl_display_roundtrip(display);
	if (!seat || !pointer_manager || !keyboard_manager) {
		fprintf(stderr, "vinput: virtual input protocols missing\n");
		return 1;
	}

	struct xkb_context *context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
	struct xkb_rule_names names = { .layout = "us" };
	struct xkb_keymap *keymap = context ? xkb_keymap_new_from_names(context,
			&names, XKB_KEYMAP_COMPILE_NO_FLAGS) : NULL;
	struct xkb_state *state = keymap ? xkb_state_new(keymap) : NULL;
	if (!state) {
		fprintf(stderr, "vinput: cannot compile the US keymap\n");
		return 1;
	}

	struct zwlr_virtual_pointer_v1 *pointer =
		zwlr_virtual_pointer_manager_v1_create_virtual_pointer(
				pointer_manager, seat);
	struct zwp_virtual_keyboard_v1 *keyboard =
		zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(
				keyboard_manager, seat);
	FILE *keymap_file = send_keymap(keyboard, keymap);
	if (!keymap_file) {
		fprintf(stderr, "vinput: cannot pass the keymap\n");
		return 1;
	}
	wl_display_roundtrip(display);
	fclose(keymap_file);
	printf("READY\n");
	fflush(stdout);

	char line[256];
	while (fgets(line, sizeof(line), stdin)) {
		unsigned x, y, w, h, code, pressed;
		char sym_name[64];
		bool ok = true;
		if (sscanf(line, "move %u %u %u %u", &x, &y, &w, &h) == 4) {
			zwlr_virtual_pointer_v1_motion_absolute(pointer, now_ms(), x, y,
					w, h);
			zwlr_virtual_pointer_v1_frame(pointer);
		} else if (sscanf(line, "button %u %u", &code, &pressed) == 2) {
			zwlr_virtual_pointer_v1_button(pointer, now_ms(), code,
					pressed ? WL_POINTER_BUTTON_STATE_PRESSED :
					WL_POINTER_BUTTON_STATE_RELEASED);
			zwlr_virtual_pointer_v1_frame(pointer);
		} else if (sscanf(line, "key %63s %u", sym_name, &pressed) == 2) {
			xkb_keysym_t sym = xkb_keysym_from_name(sym_name,
					XKB_KEYSYM_NO_FLAGS);
			xkb_keycode_t keycode = sym == XKB_KEY_NoSymbol ? 0 :
				find_keycode(keymap, sym);
			if (keycode == 0) {
				ok = false;
			} else {
				zwp_virtual_keyboard_v1_key(keyboard, now_ms(), keycode - 8,
						pressed ? WL_KEYBOARD_KEY_STATE_PRESSED :
						WL_KEYBOARD_KEY_STATE_RELEASED);
				xkb_state_update_key(state, keycode,
						pressed ? XKB_KEY_DOWN : XKB_KEY_UP);
				zwp_virtual_keyboard_v1_modifiers(keyboard,
						xkb_state_serialize_mods(state, XKB_STATE_MODS_DEPRESSED),
						xkb_state_serialize_mods(state, XKB_STATE_MODS_LATCHED),
						xkb_state_serialize_mods(state, XKB_STATE_MODS_LOCKED),
						xkb_state_serialize_layout(state,
								XKB_STATE_LAYOUT_EFFECTIVE));
			}
		} else if (strncmp(line, "quit", 4) == 0) {
			break;
		} else {
			ok = false;
		}
		if (wl_display_roundtrip(display) < 0) {
			fprintf(stderr, "vinput: lost the Wayland display\n");
			return 1;
		}
		printf(ok ? "OK\n" : "ERR\n");
		fflush(stdout);
	}

	zwp_virtual_keyboard_v1_destroy(keyboard);
	zwlr_virtual_pointer_v1_destroy(pointer);
	wl_display_roundtrip(display);
	xkb_state_unref(state);
	xkb_keymap_unref(keymap);
	xkb_context_unref(context);
	wl_display_disconnect(display);
	return 0;
}
