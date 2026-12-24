#!/usr/bin/python3
"""Checks of the floating-x11-size-hints autopkgtest (48-floating-x11-size-hints).

Each scenario starts a fresh headless sway with Xwayland and maps X11
windows with chosen WM_NORMAL_HINTS from this process (python3-xlib). sway is
driven through its IPC socket and, for mouse resizes, through a virtual
pointer that speaks the Wayland wire protocol directly. A window's size is
read both from get_tree (window_rect) and from the ConfigureNotify events the
window gets. The expected sizes are those i3 4.25.1 gives the same windows,
except where sway's own geometry differs (the scratchpad size is a window
size in sway, and sway's tab bar).

  floating-x11-size-hints.py <work directory>
"""
import errno
import glob
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time

from Xlib import X, Xutil, display

SWAY = os.environ.get("SWAY", "/usr/bin/sway")
RUN_COMMAND, GET_TREE = 0, 4
DEADLINE = 10.0
MAP_ATTEMPTS = 5
MAP_DEADLINE = 5.0
CONFIG = """output HEADLESS-1 mode 1280x800 position 0 0
xwayland force
font pango:DejaVu Sans Mono 10
focus_follows_mouse no
mouse_warping none
default_border pixel 8
default_floating_border pixel 8
for_window [class="^S"] floating enable
exec_always echo "$DISPLAY" > {work}/display.tmp && mv {work}/display.tmp {work}/display
"""
CELLS = {"base": (12, 8), "inc": (7, 15), "min": (19, 23)}
VIDEO = {"aspect": ((16, 9), (16, 9))}
BTN_LEFT = 0x110

work = sys.argv[1]
failures = []


def check(cond, what, detail=""):
    print(("ok   " if cond else "FAIL ") + what +
          (": " + detail if detail and not cond else ""), flush=True)
    if not cond:
        failures.append(what)


class Ipc:
    def __init__(self, path):
        # The socket file can exist before sway listens on it
        end = time.monotonic() + DEADLINE
        while True:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.sock.connect(path)
                return
            except OSError as e:
                self.sock.close()
                if e.errno not in (errno.ECONNREFUSED, errno.ENOENT) or time.monotonic() > end:
                    raise
                time.sleep(0.05)

    def _read(self, n):
        out = b""
        end = time.monotonic() + DEADLINE
        while len(out) < n:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.sock], [], [], left)[0]:
                raise TimeoutError("no IPC reply from sway")
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise EOFError("sway closed the IPC socket")
            out += chunk
        return out

    def call(self, kind, payload=""):
        data = payload.encode()
        self.sock.sendall(b"i3-ipc" + struct.pack("=II", len(data), kind) + data)
        length, _ = struct.unpack("=II", self._read(14)[6:])
        return json.loads(self._read(length))


def wl_string(s):
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * ((4 - len(b) % 4) % 4)


class VirtualPointer:
    """A zwlr_virtual_pointer_v1 client, for mouse resizes."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id, self.buf, self.globals = 2, b"", {}
        self.registry = self.new_id()
        self.send(1, 1, struct.pack("=I", self.registry))  # get_registry
        self.roundtrip()
        seat = self.bind("wl_seat")
        manager = self.bind("zwlr_virtual_pointer_manager_v1")
        self.ptr = self.new_id()
        self.send(manager, 0, struct.pack("=II", seat, self.ptr))
        self.roundtrip()

    def new_id(self):
        self.next_id += 1
        return self.next_id - 1

    def send(self, obj, opcode, payload=b""):
        self.sock.sendall(struct.pack("=II", obj, ((8 + len(payload)) << 16) | opcode) + payload)

    def bind(self, interface):
        for name, iface in self.globals.items():
            if iface == interface:
                new = self.new_id()
                self.send(self.registry, 0, struct.pack("=I", name) +
                          wl_string(interface) + struct.pack("=II", 1, new))
                return new
        raise RuntimeError(f"sway does not offer {interface}")

    def read(self, n):
        while len(self.buf) < n:
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError("sway closed the connection")
            self.buf += data

    def roundtrip(self):
        done = self.new_id()
        self.send(1, 0, struct.pack("=I", done))  # sync
        while True:
            self.read(8)
            obj, word = struct.unpack_from("=II", self.buf)
            self.read(word >> 16)
            payload, self.buf = self.buf[8:word >> 16], self.buf[word >> 16:]
            if obj == 1 and word & 0xFFFF == 0:
                raise RuntimeError(f"wayland error: {payload!r}")
            if obj == self.registry and word & 0xFFFF == 0:
                name, n = struct.unpack_from("=II", payload)
                self.globals[name] = payload[8:8 + n - 1].decode()
            if obj == done:
                return

    @staticmethod
    def ms():
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def move(self, x, y):
        self.send(self.ptr, 1, struct.pack("=IIIII", self.ms(), x, y, 1280, 800))
        self.send(self.ptr, 4)  # frame
        self.roundtrip()

    def button(self, pressed):
        self.send(self.ptr, 2, struct.pack("=III", self.ms(), BTN_LEFT, int(pressed)))
        self.send(self.ptr, 4)
        self.roundtrip()

    def drag(self, x, y, dx, dy, steps=10):
        self.move(x, y)
        self.button(True)
        for i in range(1, steps + 1):
            self.move(x + dx * i // steps, y + dy * i // steps)
            time.sleep(0.02)
        self.button(False)
        self.move(5, 795)


class Window:
    """One X11 window with chosen size hints."""

    def __init__(self, session, name, size, hints):
        self.s, self.name = session, name
        # With wlroots 0.19 and Xwayland 24, a new X11 window is sometimes
        # never mapped by the compositor: when Xwayland's first commit is
        # handled before the surface is associated, no further commit comes.
        # Small windows hit this most. That is not what this test checks, so
        # a window sway does not show in its tree is replaced by a new one;
        # the size checks only start once sway manages the window.
        for attempt in range(MAP_ATTEMPTS):
            self.create(size, hints)
            end = time.monotonic() + MAP_DEADLINE
            while time.monotonic() < end and not self.node():
                time.sleep(0.05)
            if self.node():
                return
            print(f"note: sway did not manage {name}, creating it again", flush=True)
            self.win.destroy()
            session.x.sync()
        raise RuntimeError(f"sway did not manage the X11 window {name}")

    def create(self, size, hints):
        scr = self.s.x.screen()
        self.win = scr.root.create_window(0, 0, size[0], size[1], 0, scr.root_depth,
                                          X.InputOutput, X.CopyFromParent,
                                          background_pixel=scr.white_pixel,
                                          event_mask=X.StructureNotifyMask)
        self.win.set_wm_class(self.name, self.name)
        self.size = tuple(size)
        self.set_hints(hints, self.name)
        self.win.map()
        self.s.x.sync()

    def set_hints(self, spec, title):
        kw, flags = {}, 0
        for key, flag, fields in (("min", Xutil.PMinSize, ("min_width", "min_height")),
                                  ("max", Xutil.PMaxSize, ("max_width", "max_height")),
                                  ("inc", Xutil.PResizeInc, ("width_inc", "height_inc")),
                                  ("base", Xutil.PBaseSize, ("base_width", "base_height"))):
            if key in spec:
                flags |= flag
                kw[fields[0]], kw[fields[1]] = spec[key]
        if "aspect" in spec:
            flags |= Xutil.PAspect
            (mn, md), (xn, xd) = spec["aspect"]
            kw["min_aspect"] = {"num": mn, "denum": md}
            kw["max_aspect"] = {"num": xn, "denum": xd}
        self.win.set_wm_normal_hints(flags=flags, **kw)
        # sway reads property changes in order: once the new title shows in
        # get_tree, the hints have been read as well
        self.win.set_wm_name(title)
        self.s.x.sync()

    def node(self, tree=None):
        def find(n):
            if (n.get("window_properties") or {}).get("class") == self.name:
                return n
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                f = find(c)
                if f:
                    return f
            return None
        return find(tree or self.s.ipc.call(GET_TREE))

    def parent(self):
        def find(n):
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                if (c.get("window_properties") or {}).get("class") == self.name:
                    return n
                f = find(c)
                if f:
                    return f
            return None
        return find(self.s.ipc.call(GET_TREE))

    def retitle(self, spec, title):
        self.set_hints(spec, title)
        end = time.monotonic() + DEADLINE
        while time.monotonic() < end and (self.node() or {}).get("name") != title:
            time.sleep(0.02)
        return self.s.settle(self)


class Session:
    """A headless sway with Xwayland."""

    def __init__(self, n, extra=""):
        self.dir = os.path.join(work, f"run-{n}")
        os.mkdir(self.dir, 0o700)
        with open(os.path.join(self.dir, "config"), "w") as f:
            f.write(CONFIG.format(work=self.dir) + extra)
        env = dict(os.environ, XDG_RUNTIME_DIR=self.dir, WLR_BACKENDS="headless",
                   WLR_RENDERER="pixman", WLR_LIBINPUT_NO_DEVICES="1")
        for var in ("DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK"):
            env.pop(var, None)
        self.log = open(os.path.join(self.dir, "sway.log"), "w")
        self.proc = subprocess.Popen([SWAY, "-c", os.path.join(self.dir, "config")], env=env,
                                     stdin=subprocess.DEVNULL, stdout=self.log,
                                     stderr=subprocess.STDOUT)
        self.x = self.ptr = None
        self.windows = []
        end = time.monotonic() + 30
        while not glob.glob(os.path.join(self.dir, "sway-ipc.*.sock")):
            if self.proc.poll() is not None or time.monotonic() > end:
                raise RuntimeError("sway did not start, see " + self.log.name)
            time.sleep(0.05)
        self.ipc = Ipc(glob.glob(os.path.join(self.dir, "sway-ipc.*.sock"))[0])
        disp_file = os.path.join(self.dir, "display")
        while not os.path.exists(disp_file) or not open(disp_file).read().strip():
            if time.monotonic() > end:
                raise RuntimeError("sway did not report Xwayland's DISPLAY")
            time.sleep(0.05)
        name = open(disp_file).read().strip()
        while True:
            try:
                self.x = display.Display(name)
                break
            except Exception:
                if time.monotonic() > end:
                    raise
                time.sleep(0.1)
        # Windows mapped before sway's X11 window manager is up are never
        # managed; it is up once _NET_SUPPORTING_WM_CHECK is on the root.
        check_atom = self.x.intern_atom("_NET_SUPPORTING_WM_CHECK")
        while not self.x.screen().root.get_full_property(check_atom, 0):
            if time.monotonic() > end:
                raise RuntimeError("sway's X11 window manager did not start")
            time.sleep(0.05)

    def pointer(self):
        if not self.ptr:
            self.ptr = VirtualPointer(glob.glob(os.path.join(self.dir, "wayland-[0-9]"))[0])
        return self.ptr

    def map(self, name, size, hints):
        w = Window(self, name, size, hints)
        self.windows.append(w)
        return w, self.settle(w)

    def settle(self, w):
        """w's node once get_tree and every window's last ConfigureNotify agree."""
        end = time.monotonic() + DEADLINE
        prev, same = None, 0
        while time.monotonic() < end:
            self.x.sync()
            while self.x.pending_events():
                ev = self.x.next_event()
                for o in self.windows:
                    if ev.type == X.ConfigureNotify and ev.window == o.win:
                        o.size = (ev.width, ev.height)
            tree = self.ipc.call(GET_TREE)
            snap = []
            agree = True
            for o in self.windows:
                node = o.node(tree)
                got = node and (node["window_rect"]["width"], node["window_rect"]["height"])
                agree = agree and got == o.size
                snap.append((got, o.size, node and node["rect"]))
            if agree and snap == prev:
                same += 1
                if same >= 2:
                    return w.node(tree)
            else:
                same = 0
            prev = snap
            time.sleep(0.02)
        return w.node()

    def cmd(self, w, command, criteria=None):
        criteria = criteria or f'[class="^{w.name}$"]'
        res = self.ipc.call(RUN_COMMAND, f"{criteria} {command}")
        return self.settle(w), [r.get("error") for r in res if not r.get("success")]

    def close(self):
        if sys.exc_info()[0]:
            self.log.flush()
            print("--- sway log tail:")
            print("".join(open(self.log.name).readlines()[-15:]))
        try:
            self.x.close()
        except Exception:
            pass
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def wsize(node):
    if node is None:
        return "no window"
    return "%dx%d" % (node["window_rect"]["width"], node["window_rect"]["height"])


def osize(node):
    if node is None:
        return "no container"
    return "%dx%d" % (node["rect"]["width"], node["rect"]["height"])


def right(node):
    return node["rect"]["x"] + node["rect"]["width"]


def main():
    n = 0

    def session(extra=""):
        nonlocal n
        n += 1
        return Session(n, extra)

    # Character cells: base 12x8, increment 7x15, minimum 19x23
    s = session()
    try:
        w, node = s.map("S1", (573, 370), CELLS)
        check(wsize(node) == "572x368", "mapped on the cell grid", wsize(node))
        node, _ = s.cmd(w, "resize set 400 300")
        check(wsize(node) == "383x278", "resize set rounds down to the grid", wsize(node))
        node, _ = s.cmd(w, "resize grow width 1 px")
        check(wsize(node) == "390x278", "grow moves at least one increment", wsize(node))
        edge = right(node)
        node, _ = s.cmd(w, "resize grow left 10 px")
        check(wsize(node) == "397x278", "grow left adds the amount, then rounds", wsize(node))
        check(right(node) == edge, "grow left keeps the right edge")
        node, _ = s.cmd(w, "resize shrink width 0 px")
        check(wsize(node) == "390x278", "shrink by 0 still shrinks one increment", wsize(node))
        node, _ = s.cmd(w, "resize shrink height 1 px")
        check(wsize(node) == "390x263", "shrink moves at least one increment", wsize(node))
        node = w.retitle(dict(CELLS, inc=(9, 18)), "S1b")
        check(wsize(node) == "390x263", "a hint change alone does not resize", wsize(node))
        node, _ = s.cmd(w, "resize grow width 1 px")
        check(wsize(node) == "399x260", "the next resize uses the new hints on both axes", wsize(node))
        node, _ = s.cmd(w, "floating disable")
        check(wsize(node) == "1264x784", "tiled windows are not adjusted", wsize(node))
    finally:
        s.close()

    # Aspect ratio 16:9
    s = session()
    try:
        w, node = s.map("S2", (640, 400), VIDEO)
        check(wsize(node) == "640x360", "mapped at the aspect ratio", wsize(node))
        node, _ = s.cmd(w, "resize set 600 600")
        check(wsize(node) == "585x329", "resize set: the width decides", wsize(node))
        left = node["rect"]["x"]
        node, _ = s.cmd(w, "resize set height 500 px")
        check(wsize(node) == "860x484", "resize set height: the height decides", wsize(node))
        check(node["rect"]["x"] == left, "the width the ratio changes keeps its left edge",
              f"{left} -> {node['rect']['x']}")
        node, _ = s.cmd(w, "resize grow height 30 px")
        check(wsize(node) == "914x514", "grow height: the height decides", wsize(node))
        node, err = s.cmd(w, "resize shrink width 1 px")
        check(wsize(node) == "914x514" and err == ["Cannot resize any further"],
              "a step the ratio rounds back is refused", f"{wsize(node)} {err}")
        # The refusal is a failure, not a parse error, so the rest of the
        # command list still runs (42-command-failures-like-i3)
        res = s.ipc.call(RUN_COMMAND, '[class="^S2$"] resize shrink width 1 px, mark S2')
        node = s.settle(w)
        got = [(r.get("success"), r.get("parse_error", False), r.get("error")) for r in res]
        check(got == [(False, False, "Cannot resize any further"), (True, False, None)] and
              node["marks"] == ["S2"],
              "the refused step fails without a parse error and the list goes on",
              json.dumps(res))
        node, _ = s.cmd(w, "fullscreen enable")
        check(wsize(node) == "1280x800", "fullscreen ignores the ratio", wsize(node))
        node, _ = s.cmd(w, "fullscreen disable")
        check(wsize(node) == "914x514", "leaving fullscreen restores the size", wsize(node))
    finally:
        s.close()

    # Minimum and maximum size hints, and floating_maximum_size on the window
    s = session("floating_maximum_size 550 x 1000\n")
    try:
        w, node = s.map("S3", (400, 300), {"min": (200, 150), "max": (600, 450)})
        node, _ = s.cmd(w, "resize set 100 100")
        check(wsize(node) == "200x150", "resize set stops at the minimum hint", wsize(node))
        node, _ = s.cmd(w, "resize grow height 500 px")
        check(wsize(node) == "200x450", "grow stops at the maximum hint", wsize(node))
        node, _ = s.cmd(w, "resize set 900 900")
        check(wsize(node) == "550x450", "floating_maximum_size limits the window size", wsize(node))
    finally:
        s.close()

    # floating_minimum_size applies to the window size, after the hints
    s = session()
    try:
        w, node = s.map("S4", (60, 40), {"inc": (7, 15)})
        check(wsize(node) == "75x50", "the default minimum applies after rounding", wsize(node))
        node, _ = s.cmd(w, "resize grow width 1 px")
        check(wsize(node) == "77x50", "grow from the minimum", wsize(node))
    finally:
        s.close()

    # Mouse resizes: border drags follow the pointer, rounded down to the grid
    s = session()
    try:
        w, node = s.map("S5", (573, 370), CELLS)
        r = node["rect"]
        s.pointer().drag(r["x"] + r["width"] - 4, r["y"] + r["height"] // 2, 50, 0)
        node = s.settle(w)
        check(wsize(node) == "621x368", "a right border drag rounds down to the grid",
              wsize(node))
        check(node["rect"]["x"] == r["x"], "a right border drag keeps the left edge")
        r = node["rect"]
        s.pointer().drag(r["x"] + 4, r["y"] + r["height"] // 2, -30, 0)
        node = s.settle(w)
        check(wsize(node) == "649x368", "a left border drag rounds down to the grid",
              wsize(node))
        check(right(node) == r["x"] + r["width"], "a left border drag keeps the right edge")
        r = node["rect"]
        bottom = r["y"] + r["height"] - 4
        s.pointer().drag(r["x"] + r["width"] // 2, bottom, 0, 2 - bottom)
        node = s.settle(w)
        check(wsize(node) == "649x50", "a drag past the opposite edge stops at the minimum",
              wsize(node))
        check(node["rect"]["y"] == r["y"], "a bottom border drag keeps the top edge")
    finally:
        s.close()

    # A tiled window sent to the scratchpad: half the workspace's width and
    # three quarters of its height, as a window size, then the hints
    s = session()
    try:
        w, node = s.map("T6", (300, 200), CELLS)
        check(node["type"] == "con", "a window without a rule maps tiled", node["type"])
        node, _ = s.cmd(w, "move scratchpad")
        node, _ = s.cmd(w, "scratchpad show")
        check(wsize(node) == "635x593", "move scratchpad sizes the window from its hints",
              wsize(node))
        check(abs(node["rect"]["x"] - (1280 - node["rect"]["width"]) // 2) <= 1 and
              abs(node["rect"]["y"] - (800 - node["rect"]["height"]) // 2) <= 1,
              "the scratchpad window is centred at that size", json.dumps(node["rect"]))
        node, _ = s.cmd(w, "scratchpad show")
        node, _ = s.cmd(w, "scratchpad show")
        check(wsize(node) == "635x593", "scratchpad show keeps the size", wsize(node))
    finally:
        s.close()

    # A floating tabbed container is sized from its focused X11 child's hints
    s = session()
    try:
        a, _ = s.map("T7a", (300, 200), CELLS)
        b, _ = s.map("T7b", (300, 200), {})
        s.cmd(a, "layout tabbed")
        s.cmd(a, "focus")
        s.ipc.call(RUN_COMMAND, "focus parent")
        s.ipc.call(RUN_COMMAND, "floating enable")
        node = s.settle(a)
        con = a.parent()
        check(con is not None and con["type"] == "floating_con" and con["layout"] == "tabbed",
              "the two windows float in a tabbed container", json.dumps(con and con["layout"]))
        check(wsize(node) == "621x563", "the container takes the focused child's hints",
              wsize(node))
        deco = (con["rect"]["width"] - node["window_rect"]["width"],
                con["rect"]["height"] - node["window_rect"]["height"])
        node, _ = s.cmd(a, "resize grow width 1 px", f"[con_id={con['id']}]")
        con = a.parent()
        check(wsize(node) == "628x563", "grow on the container moves one child increment",
              wsize(node))
        check(osize(con) == "%dx%d" % (628 + deco[0], 563 + deco[1]),
              "the container keeps its decorations around the child", osize(con))
    finally:
        s.close()

    return 1 if failures else 0


if __name__ == "__main__":
    shutil.rmtree(os.path.join(work, "run-1"), ignore_errors=True)
    sys.exit(main())
