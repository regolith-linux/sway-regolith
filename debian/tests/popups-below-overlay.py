#!/usr/bin/python3
"""Driver of the popups-below-overlay autopkgtest.

One client maps a tiled window (green) with a popup (red), an overlay layer
surface (blue) that partly covers the popup, and a popup of the overlay
surface itself (yellow). grim captures of the output show which surface is on
top where they overlap:

- a window's popup stays below the overlay surface, whether it was opened
  before or after the overlay surface mapped;
- it stays above its window;
- the overlay surface's own popup stays above the overlay surface;
- an overlay surface moved to the top layer goes below the window's popup,
  and covers it again once moved back, taking its own popup along both ways.

Uses only the Python standard library: the client speaks the Wayland wire
protocol directly.
"""
import array
import os
import socket
import struct
import subprocess
import sys
import time

WORK = sys.argv[1]
WIDTH, HEIGHT = 1280, 720
GREEN, RED, BLUE, YELLOW = 0x00FF00, 0xFF0000, 0x0000FF, 0xFFFF00
NAMES = {GREEN: "green (window)", RED: "red (window popup)",
         BLUE: "blue (overlay surface)", YELLOW: "yellow (overlay popup)"}
LAYER_TOP, LAYER_OVERLAY = 2, 3
ANCHOR_TOP_LEFT, GRAVITY_BOTTOM_RIGHT = 5, 8
XRGB8888 = 1

# Where things go: the window popup covers (100,100)-(500,400), the overlay
# surface (300,200)-(700,500), the overlay's popup (500,400)-(800,600).
POPUP_ONLY = (200, 150)      # window popup over the window
OVERLAP = (400, 300)         # window popup and overlay surface
OVERLAY_ONLY = (650, 250)    # overlay surface over the window
OVERLAY_POPUP = (600, 450)   # overlay popup over the overlay surface
WINDOW_ONLY = (1000, 650)

failures = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


def wl_string(s):
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * ((4 - len(b) % 4) % 4)


class Client:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id, self.buf, self.globals = 2, b"", {}
        self.handlers = {}
        self.registry = self.new_id()
        self.handlers[self.registry] = self.on_registry
        self.send(1, 1, struct.pack("=I", self.registry))  # get_registry
        self.roundtrip()
        self.compositor = self.bind("wl_compositor", 4)
        self.shm = self.bind("wl_shm", 1)
        self.wm = self.bind("xdg_wm_base", 2)
        self.handlers[self.wm] = self.on_wm_base
        self.layer_shell = self.bind("zwlr_layer_shell_v1", 2)

    def new_id(self):
        self.next_id += 1
        return self.next_id - 1

    def send(self, obj, opcode, payload=b"", fd=None):
        msg = struct.pack("=II", obj, ((8 + len(payload)) << 16) | opcode) + payload
        if fd is None:
            self.sock.sendall(msg)
        else:
            fds = array.array("i", [fd])
            self.sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])

    def bind(self, interface, version):
        for name, (iface, offered) in self.globals.items():
            if iface == interface:
                new = self.new_id()
                self.send(self.registry, 0, struct.pack("=I", name) +
                          wl_string(interface) +
                          struct.pack("=II", min(version, offered), new))
                return new
        raise RuntimeError(f"sway does not offer {interface}")

    def on_registry(self, opcode, payload):
        if opcode == 0:
            name, n = struct.unpack_from("=II", payload)
            iface = payload[8:8 + n - 1].decode()
            offset = 8 + n + (4 - n % 4) % 4
            self.globals[name] = (iface, struct.unpack_from("=I", payload, offset)[0])

    def on_wm_base(self, opcode, payload):
        if opcode == 0:  # ping
            self.send(self.wm, 3, payload[:4])  # pong

    def read(self, n):
        while len(self.buf) < n:
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError("sway closed the connection")
            self.buf += data

    def dispatch_one(self):
        self.read(8)
        obj, word = struct.unpack_from("=II", self.buf)
        self.read(word >> 16)
        payload, self.buf = self.buf[8:word >> 16], self.buf[word >> 16:]
        opcode = word & 0xFFFF
        if obj == 1 and opcode == 0:
            oid, code = struct.unpack_from("=II", payload)
            raise RuntimeError(f"wayland error on object {oid}, code {code}: "
                               f"{payload[12:]!r}")
        handler = self.handlers.get(obj)
        if handler:
            handler(opcode, payload)
        return obj

    def roundtrip(self):
        done = self.new_id()
        self.send(1, 0, struct.pack("=I", done))  # sync
        while self.dispatch_one() != done:
            pass

    def buffer(self, width, height, color):
        stride = width * 4
        size = stride * height
        fd = os.memfd_create("buffer")
        os.write(fd, struct.pack("=I", color) * (width * height))
        pool = self.new_id()
        self.send(self.shm, 0, struct.pack("=Ii", pool, size), fd)
        os.close(fd)
        buf = self.new_id()
        self.send(pool, 0, struct.pack("=Iiiiii", buf, 0, width, height, stride, XRGB8888))
        self.send(pool, 1)  # destroy the pool, the buffer keeps it
        return buf

    def surface(self):
        surface = self.new_id()
        self.send(self.compositor, 0, struct.pack("=I", surface))
        return surface

    def show(self, surface, width, height, color):
        self.send(surface, 1, struct.pack("=Iii", self.buffer(width, height, color), 0, 0))
        self.send(surface, 2, struct.pack("=iiii", 0, 0, width, height))  # damage
        self.send(surface, 6)  # commit

    def wait_configure(self, xdg_or_layer, ack_opcode, state):
        """Waits for a configure of an xdg_surface or a layer surface, acks it."""
        state.clear()

        def on_configure(opcode, payload):
            if opcode == 0:
                state["serial"] = struct.unpack_from("=I", payload)[0]
                if len(payload) >= 12:
                    state["size"] = struct.unpack_from("=II", payload, 4)
        self.handlers[xdg_or_layer] = on_configure
        deadline = time.monotonic() + 10
        while "serial" not in state:
            if time.monotonic() > deadline:
                raise RuntimeError("no configure from sway")
            self.roundtrip()
        self.send(xdg_or_layer, ack_opcode, struct.pack("=I", state["serial"]))

    def toplevel(self, color):
        surface = self.surface()
        xdg = self.new_id()
        self.send(self.wm, 2, struct.pack("=II", xdg, surface))
        top = self.new_id()
        self.send(xdg, 1, struct.pack("=I", top))
        size = {}

        def on_toplevel(opcode, payload):
            if opcode == 0:
                size["wh"] = struct.unpack_from("=ii", payload)
        self.handlers[top] = on_toplevel
        self.send(top, 3, wl_string("popup-test"))  # set_app_id
        self.send(surface, 6)
        state = {}
        self.wait_configure(xdg, 4, state)
        w, h = size.get("wh", (0, 0))
        self.show(surface, w or WIDTH, h or HEIGHT, color)

        # later configures (the tiled size, which is the output's) are acked
        # with the same buffer
        def on_configure(opcode, payload):
            if opcode == 0:
                self.send(xdg, 4, payload[:4])
                self.send(surface, 6)
        self.handlers[xdg] = on_configure
        self.roundtrip()
        return surface, xdg

    def popup(self, parent_xdg, x, y, width, height, color, layer_surface=None):
        pos = self.new_id()
        self.send(self.wm, 1, struct.pack("=I", pos))
        self.send(pos, 1, struct.pack("=ii", width, height))
        self.send(pos, 2, struct.pack("=iiii", x, y, 1, 1))
        self.send(pos, 3, struct.pack("=I", ANCHOR_TOP_LEFT))
        self.send(pos, 4, struct.pack("=I", GRAVITY_BOTTOM_RIGHT))
        surface = self.surface()
        xdg = self.new_id()
        self.send(self.wm, 2, struct.pack("=II", xdg, surface))
        popup = self.new_id()
        self.send(xdg, 2, struct.pack("=III", popup, parent_xdg or 0, pos))
        if layer_surface:
            self.send(layer_surface, 5, struct.pack("=I", popup))  # get_popup
        self.send(pos, 0)
        self.send(surface, 6)
        state = {}
        self.wait_configure(xdg, 4, state)
        self.show(surface, width, height, color)
        self.roundtrip()
        return surface, xdg, popup

    def close_popup(self, surface, xdg, popup):
        self.send(popup, 0)
        self.send(xdg, 0)
        self.send(surface, 0)
        self.roundtrip()

    def overlay(self, x, y, width, height, color):
        surface = self.surface()
        layer = self.new_id()
        self.send(self.layer_shell, 0, struct.pack("=III", layer, surface, 0) +
                  struct.pack("=I", LAYER_OVERLAY) + wl_string("popup-test"))
        self.send(layer, 0, struct.pack("=II", width, height))  # set_size
        self.send(layer, 1, struct.pack("=I", 1 | 4))  # anchor top | left
        self.send(layer, 3, struct.pack("=iiii", y, 0, 0, x))  # margin
        self.send(surface, 6)
        state = {}
        self.wait_configure(layer, 6, state)
        self.show(surface, width, height, color)
        self.roundtrip()
        return surface, layer

    def set_layer(self, surface, layer, value):
        self.send(layer, 8, struct.pack("=I", value))
        self.send(surface, 6)
        self.roundtrip()


def capture():
    path = os.path.join(WORK, "shot.ppm")
    subprocess.run(["grim", "-t", "ppm", path], check=True)
    data = open(path, "rb").read()
    magic, size, maxval, px = data.split(b"\n", 3)
    assert magic == b"P6" and maxval == b"255", "unexpected grim output"
    width, _ = map(int, size.split())

    def pixel(point):
        i = (point[1] * width + point[0]) * 3
        return int.from_bytes(px[i:i + 3], "big")
    return pixel


def expect(what, wanted):
    """wanted: {point: colour}. Retries for a while, the frame may be late."""
    deadline = time.monotonic() + 3
    while True:
        pixel = capture()
        got = {p: pixel(p) for p in wanted}
        if got == wanted or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    for p, colour in wanted.items():
        seen = NAMES.get(got[p], f"#{got[p]:06x}")
        check(got[p] == colour, f"{what}: at {p} {NAMES[colour]} is on top (seen {seen})")


def main():
    client = Client(os.path.join(os.environ["XDG_RUNTIME_DIR"],
                                 os.environ["WAYLAND_DISPLAY"]))
    _, window = client.toplevel(GREEN)
    popup = client.popup(window, 100, 100, 400, 300, RED)
    expect("window and its popup", {POPUP_ONLY: RED, OVERLAP: RED,
                                    WINDOW_ONLY: GREEN})

    overlay_surface, overlay = client.overlay(300, 200, 400, 300, BLUE)
    expect("overlay mapped after the window popup opened",
           {OVERLAP: BLUE, POPUP_ONLY: RED, OVERLAY_ONLY: BLUE, WINDOW_ONLY: GREEN})

    client.close_popup(*popup)
    popup = client.popup(window, 100, 100, 400, 300, RED)
    expect("window popup opened while the overlay is shown",
           {OVERLAP: BLUE, POPUP_ONLY: RED, OVERLAY_ONLY: BLUE})

    client.popup(None, 200, 200, 300, 200, YELLOW, layer_surface=overlay)
    expect("overlay surface opened its own popup",
           {OVERLAY_POPUP: YELLOW, OVERLAP: BLUE, POPUP_ONLY: RED})

    client.set_layer(overlay_surface, overlay, LAYER_TOP)
    expect("overlay surface moved to the top layer",
           {OVERLAP: RED, OVERLAY_ONLY: BLUE, OVERLAY_POPUP: YELLOW})

    client.set_layer(overlay_surface, overlay, LAYER_OVERLAY)
    expect("surface moved back to the overlay layer",
           {OVERLAP: BLUE, OVERLAY_ONLY: BLUE, OVERLAY_POPUP: YELLOW, POPUP_ONLY: RED})

    if failures:
        print(f"{len(failures)} check(s) failed", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
