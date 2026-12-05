#!/usr/bin/python3
"""Client side of the xdg-popups-before-map autopkgtest.

Starts headless sway sessions and drives an xdg-shell client that creates
popups at the moments sway used to leave them unanswered: before its
toplevel's first buffer (also the way GTK 4 does it, waiting for the popup
before it handles the toplevel), after the toplevel unmapped and before it
came back, under a popup that waits as well, and while the toplevel is
hidden in the scratchpad. Checks which of xdg_surface.configure,
xdg_popup.popup_done and xdg_popup.repositioned each popup gets, when, and
at which position. Uses only the Python standard library: the client speaks
the Wayland wire protocol directly.
"""
import array
import json
import os
import select
import socket
import struct
import subprocess
import sys
import time

WORK = sys.argv[1]
ONLY = sys.argv[2:]
ANSWER_WAIT = 2.0
failures = []

# Window: 400x300 at (860, 100) on a 1280x800 output, so a popup beside its
# right edge doesn't fit and has to be flipped to its left side.
WIN_X, WIN_Y, WIN_W, WIN_H = 860, 100, 400, 300
# xdg_positioner: anchor right, gravity right, flip_x
BESIDE = dict(size=(100, 100), rect=(390, 100, 10, 100), anchor=4, gravity=4, adjust=4)
BESIDE_ASKED = (400, 100, 100, 100)
BESIDE_FLIPPED = (290, 100, 100, 100)
# a nested popup beside the right edge of its parent popup
NESTED = dict(size=(100, 100), rect=(90, 0, 10, 100), anchor=4, gravity=4, adjust=4)
NESTED_ASKED = (100, 0, 100, 100)
NESTED_FLIPPED = (-10, 0, 100, 100)
# centred on the window, fits anyway
CENTRE = dict(size=(100, 100), rect=(150, 100, 100, 100), anchor=0, gravity=0, adjust=4)
CENTRE_PLACED = (150, 100, 100, 100)


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


def wl_string(s):
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * ((4 - len(b) % 4) % 4)


class Client:
    """A minimal wl_compositor + wl_shm + xdg_wm_base client."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id, self.buf, self.globals = 2, b"", {}
        self.handlers = {}
        self.registry = self.new_id(self.on_registry)
        self.send(1, 1, struct.pack("=I", self.registry))  # get_registry
        self.roundtrip()
        self.comp = self.bind("wl_compositor", 4)
        self.shm = self.bind("wl_shm", 1)
        self.wm = self.bind("xdg_wm_base", 3, self.on_wm_base)
        # wl_surface.enter needs the outputs bound
        for name, (iface, _) in list(self.globals.items()):
            if iface == "wl_output":
                self.send(self.registry, 0, struct.pack("=I", name) + wl_string(iface) +
                          struct.pack("=II", 1, self.new_id()))
        self.roundtrip()

    def new_id(self, handler=None):
        self.next_id += 1
        if handler:
            self.handlers[self.next_id - 1] = handler
        return self.next_id - 1

    def send(self, obj, opcode, payload=b"", fd=None):
        msg = struct.pack("=II", obj, ((8 + len(payload)) << 16) | opcode) + payload
        if fd is None:
            self.sock.sendall(msg)
        else:
            fds = array.array("i", [fd])
            self.sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])

    def bind(self, interface, version, handler=None):
        for name, (iface, ver) in self.globals.items():
            if iface == interface:
                new = self.new_id(handler)
                self.send(self.registry, 0, struct.pack("=I", name) + wl_string(interface) +
                          struct.pack("=II", min(version, ver), new))
                return new
        raise RuntimeError(f"sway does not offer {interface}")

    def on_registry(self, opcode, payload):
        if opcode == 0:
            name, n = struct.unpack_from("=II", payload)
            iface = payload[8:8 + n - 1].decode()
            ver = struct.unpack_from("=I", payload, 8 + (n + 3) // 4 * 4)[0]
            self.globals[name] = (iface, ver)

    def on_wm_base(self, opcode, payload):
        if opcode == 0:  # ping
            self.send(self.wm, 3, payload[:4])

    def dispatch_one(self, timeout):
        if len(self.buf) < 8 or len(self.buf) < struct.unpack_from("=II", self.buf)[1] >> 16:
            ready, _, _ = select.select([self.sock], [], [], timeout)
            if not ready:
                return False
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError("sway closed the connection")
            self.buf += data
            return True
        obj, word = struct.unpack_from("=II", self.buf)
        size = word >> 16
        payload, self.buf = self.buf[8:size], self.buf[size:]
        if obj == 1 and word & 0xFFFF == 0:
            oid, code = struct.unpack_from("=II", payload)
            raise RuntimeError(f"wayland error on object {oid}: code {code}")
        handler = self.handlers.get(obj)
        if handler:
            handler(word & 0xFFFF, payload)
        return True

    def roundtrip(self):
        done = []
        cb = self.new_id(lambda op, p: done.append(1))
        self.send(1, 0, struct.pack("=I", cb))  # sync
        while not done:
            self.dispatch_one(5.0)

    def wait(self, cond, timeout):
        end = time.monotonic() + timeout
        while not cond():
            left = end - time.monotonic()
            if left <= 0:
                return False
            self.dispatch_one(left)
        return True

    def buffer(self, w, h):
        fd = os.memfd_create("buffer")
        size = w * h * 4
        os.ftruncate(fd, size)
        os.pwrite(fd, b"\x80\x80\x80\xff" * (w * h), 0)
        pool = self.new_id()
        self.send(self.shm, 0, struct.pack("=Ii", pool, size), fd)
        os.close(fd)
        buf = self.new_id()
        self.send(pool, 0, struct.pack("=IiiiiI", buf, 0, w, h, w * 4, 0))  # argb8888
        self.send(pool, 1)  # destroy pool
        return buf


class Toplevel:
    def __init__(self, c, app_id):
        self.c = c
        self.serial = None
        self.configured = False
        self.mapped_at = None
        self.surface = c.new_id()
        c.send(c.comp, 0, struct.pack("=I", self.surface))
        self.xdg = c.new_id(self.on_xdg)
        c.send(c.wm, 2, struct.pack("=II", self.xdg, self.surface))
        self.top = c.new_id()
        c.send(self.xdg, 1, struct.pack("=I", self.top))
        c.send(self.top, 3, wl_string(app_id))  # set_app_id
        c.send(self.surface, 6)  # initial commit

    def on_xdg(self, opcode, payload):
        if opcode == 0:
            self.serial = struct.unpack_from("=I", payload)[0]
            self.configured = True

    def map(self):
        """Ack the latest configure and attach a buffer, like a client does
        once it handles its first configure."""
        assert self.c.wait(lambda: self.configured, 5.0), "toplevel never configured"
        self.c.send(self.xdg, 4, struct.pack("=I", self.serial))  # ack_configure
        buf = self.c.buffer(WIN_W, WIN_H)
        self.c.send(self.surface, 1, struct.pack("=Iii", buf, 0, 0))
        self.c.send(self.surface, 2, struct.pack("=iiii", 0, 0, WIN_W, WIN_H))
        self.c.send(self.surface, 6)
        self.mapped_at = time.monotonic()
        self.c.roundtrip()

    def set_app_id(self, app_id):
        self.c.send(self.top, 3, wl_string(app_id))

    def unmap(self):
        self.c.send(self.surface, 1, struct.pack("=Iii", 0, 0, 0))  # attach NULL
        self.c.send(self.surface, 6)
        self.configured = False
        self.mapped_at = None
        self.c.roundtrip()
        self.c.send(self.surface, 6)  # a new initial commit, to be shown again
        self.c.roundtrip()


class Popup:
    def __init__(self, c, parent_xdg, spec, label):
        self.c, self.label = c, label
        self.configures = []  # (time, (x, y, w, h)) per xdg_surface.configure
        self.pending = None
        self.done, self.repositioned, self.enters, self.frames = [], [], [], []
        pos = self.positioner(spec)
        self.surface = c.new_id(self.on_surface)
        c.send(c.comp, 0, struct.pack("=I", self.surface))
        self.xdg = c.new_id(self.on_xdg)
        c.send(c.wm, 2, struct.pack("=II", self.xdg, self.surface))
        self.popup = c.new_id(self.on_popup)
        c.send(self.xdg, 2, struct.pack("=III", self.popup, parent_xdg, pos))
        c.send(pos, 0)  # destroy positioner
        c.send(self.surface, 6)  # initial commit
        self.committed_at = time.monotonic()

    def positioner(self, spec):
        c = self.c
        pos = c.new_id()
        c.send(c.wm, 1, struct.pack("=I", pos))
        c.send(pos, 1, struct.pack("=ii", *spec["size"]))
        c.send(pos, 2, struct.pack("=iiii", *spec["rect"]))
        c.send(pos, 3, struct.pack("=I", spec["anchor"]))
        c.send(pos, 4, struct.pack("=I", spec["gravity"]))
        c.send(pos, 5, struct.pack("=I", spec["adjust"]))
        return pos

    def on_surface(self, opcode, payload):
        if opcode == 0:  # wl_surface.enter
            self.enters.append(time.monotonic())

    def on_xdg(self, opcode, payload):
        if opcode == 0:
            self.serial = struct.unpack_from("=I", payload)[0]
            self.configures.append((time.monotonic(), self.pending))

    def on_popup(self, opcode, payload):
        if opcode == 0:
            self.pending = struct.unpack_from("=iiii", payload)
        elif opcode == 1:
            self.done.append(time.monotonic())
        elif opcode == 2:
            self.repositioned.append(struct.unpack_from("=I", payload)[0])

    def answered(self):
        return bool(self.configures or self.done)

    def ack_and_commit(self, frame=False):
        """Ack the latest configure and commit a buffer of its size,
        optionally asking for a frame callback."""
        self.c.send(self.xdg, 4, struct.pack("=I", self.serial))
        g = self.configures[-1][1]
        buf = self.c.buffer(g[2], g[3])
        self.c.send(self.surface, 1, struct.pack("=Iii", buf, 0, 0))
        if frame:
            cb = self.c.new_id(lambda op, p: self.frames.append(time.monotonic()))
            self.c.send(self.surface, 3, struct.pack("=I", cb))
        self.c.send(self.surface, 6)
        self.c.roundtrip()

    def reposition(self, spec, token):
        pos = self.positioner(spec)
        self.c.send(self.popup, 2, struct.pack("=II", pos, token))
        self.c.send(pos, 0)

    def destroy(self):
        self.c.send(self.popup, 0)
        self.c.send(self.xdg, 0)
        self.c.send(self.surface, 0)

    def after(self, t):
        return [g for when, g in self.configures if t is not None and when >= t]

    def describe(self, since):
        if self.done:
            return f"popup_done +{self.done[0] - since:.3f}s"
        if not self.configures:
            return "no answer"
        return ", ".join(f"configure +{when - since:.3f}s at {g}" for when, g in self.configures)


class Session:
    count = 0

    def __init__(self, outputs=1):
        Session.count += 1
        self.dir = os.path.join(WORK, f"s{Session.count}")
        run = os.path.join(self.dir, "run")
        os.makedirs(run, 0o700)
        self.env = dict(os.environ, XDG_RUNTIME_DIR=run, WLR_HEADLESS_OUTPUTS=str(outputs))
        for var in ("WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY"):
            self.env.pop(var, None)
        config = ["xwayland disable",
                  "output HEADLESS-1 mode --custom 1280x800 position 0 0",
                  "output HEADLESS-2 mode --custom 1280x800 position 1280 0",
                  "workspace 1 output HEADLESS-1", "workspace 2 output HEADLESS-2",
                  "no_focus [app_id=probe-second]",
                  "assign [app_id=probe-second] workspace 2",
                  f"for_window [app_id=probe] floating enable, border none, "
                  f"move absolute position {WIN_X} {WIN_Y}",
                  f"for_window [app_id=probe-remap] floating enable, border none, "
                  f"move absolute position {WIN_X} {WIN_Y}",
                  f"for_window [app_id=probe-second] floating enable, border none, "
                  f"move absolute position {1280 + WIN_X} {WIN_Y}"]
        with open(os.path.join(self.dir, "config"), "w") as f:
            f.write("\n".join(config) + "\n")
        self.log = open(os.path.join(self.dir, "sway.log"), "w")
        self.proc = subprocess.Popen(["sway", "-c", os.path.join(self.dir, "config")],
                                     env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            names = os.listdir(run)
            ipc = [n for n in names if n.startswith("sway-ipc.")]
            way = [n for n in names if n.startswith("wayland-") and not n.endswith(".lock")]
            if ipc and way:
                self.env["SWAYSOCK"] = os.path.join(run, ipc[0])
                if self.swaymsg_rc("-t", "get_version") == 0:
                    break
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("headless sway did not start")
        self.cmd("workspace 1")
        self.client = Client(os.path.join(run, way[0]))

    def close(self):
        self.proc.terminate()
        self.proc.wait()

    def swaymsg_rc(self, *args):
        return subprocess.run(["swaymsg", *args], env=self.env, capture_output=True).returncode

    def cmd(self, command):
        out = subprocess.run(["swaymsg", "-r", command], env=self.env, capture_output=True,
                             text=True).stdout
        return json.loads(out)

    def alive(self):
        return self.proc.poll() is None and self.swaymsg_rc("-t", "get_version") == 0

    def window(self, app_id):
        tree = json.loads(subprocess.run(["swaymsg", "-r", "-t", "get_tree"], env=self.env,
                                         capture_output=True, text=True).stdout)
        stack = [tree]
        while stack:
            n = stack.pop()
            if n.get("app_id") == app_id:
                return n
            stack += n.get("nodes", []) + n.get("floating_nodes", [])
        return None


def answered_unmapped(p, asked, what):
    """The popup's initial commit came while the window isn't mapped: it is
    configured right away, at the position asked for."""
    p.c.wait(p.answered, ANSWER_WAIT)
    check(bool(p.configures) and not p.done,
          f"{what}: configured before the window maps ({p.describe(p.committed_at)})")
    if p.configures:
        check(p.configures[0][0] - p.committed_at <= ANSWER_WAIT,
              f"{what}: within {ANSWER_WAIT:.0f} s of its initial commit")
        check(p.configures[0][1] == asked, f"{what}: at the position asked for {asked}")


def placed_on_map(p, top, expected, what):
    """Once the window maps, the popup is configured again, placed."""
    p.c.wait(lambda: expected in p.after(top.mapped_at), ANSWER_WAIT)
    p.c.wait(lambda: False, 0.2)  # nothing else should follow
    later = p.after(top.mapped_at)
    check(bool(later) and later[-1] == expected and not p.done,
          f"{what}: placed at {expected} after the window mapped ({p.describe(top.mapped_at)})")
    if later:
        when = [w for w, g in p.configures if w >= top.mapped_at][-1]
        check(when - top.mapped_at <= ANSWER_WAIT,
              f"{what}: within {ANSWER_WAIT:.0f} s of the mapping commit")
    check(not p.repositioned, f"{what}: no repositioned event (none asked for)")


def case_visible():
    """Control: a popup of a mapped, visible window, as before."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    top.map()
    p = Popup(c, top.xdg, BESIDE, "p0")
    c.wait(p.answered, ANSWER_WAIT)
    c.wait(lambda: False, 0.3)
    check([g for _, g in p.configures] == [BESIDE_FLIPPED] and not p.repositioned,
          f"visible-window popup: one configure, at {BESIDE_FLIPPED} ({p.describe(p.committed_at)})")
    p.ack_and_commit()
    p.reposition(CENTRE, 7)
    c.wait(lambda: len(p.configures) > 1, ANSWER_WAIT)
    check(p.repositioned == [7] and p.configures[-1][1] == CENTRE_PLACED,
          f"visible-window popup: reposition answered with repositioned 7 and {CENTRE_PLACED}"
          f" (got {p.repositioned}, {p.configures[-1][1]})")
    s.close()


def case_gtk_like():
    """Like GTK 4: present the window and open a popup in the same go, then
    wait for the popup's configure before handling the window's own."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    p = Popup(c, top.xdg, BESIDE, "p0")
    answered_unmapped(p, BESIDE_ASKED, "blocking popup")
    if not p.configures:
        s.close()
        return
    # GTK draws the popup right after its configure, and waits for the
    # popup's frame callback before it draws the window
    p.ack_and_commit(frame=True)
    c.wait(lambda: p.frames, ANSWER_WAIT)
    check(bool(p.frames), "blocking popup: its frame callback is done before the window maps")
    top.map()
    placed_on_map(p, top, BESIDE_FLIPPED, "blocking popup")
    if p.after(top.mapped_at):
        p.ack_and_commit()
        c.wait(lambda: p.enters, ANSWER_WAIT)
        check(bool(p.enters), "blocking popup: shown on the output once placed")
    win = s.window("probe")
    check(win is not None and (win["rect"]["x"], win["rect"]["y"]) == (WIN_X, WIN_Y),
          "blocking popup: window placed by its for_window rule")
    check(s.alive(), "blocking popup: sway alive")
    s.close()


def case_same_breath():
    """Map the window and open a popup in the same breath: the popup's
    initial commit comes before the window has handled its first configure."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    p = Popup(c, top.xdg, BESIDE, "p0")
    c.roundtrip()
    top.map()
    placed_on_map(p, top, BESIDE_FLIPPED, "same-breath popup")
    # the configure asked-for position may be merged into the placed one
    seq = [g for _, g in p.configures]
    check(seq in ([BESIDE_ASKED, BESIDE_FLIPPED], [BESIDE_FLIPPED]),
          f"same-breath popup: configures {seq}")
    check(s.alive(), "same-breath popup: sway alive")
    s.close()


def case_remap():
    """Unmap the window with a NULL buffer, open a popup, map it again."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    top.map()
    top.unmap()
    # sway runs a for_window rule once per window: switch, while unmapped, to
    # the app_id of a rule that places the remapped window at the same spot
    top.set_app_id("probe-remap")
    c.wait(lambda: top.configured, 5.0)
    p = Popup(c, top.xdg, BESIDE, "p0")
    answered_unmapped(p, BESIDE_ASKED, "remap popup")
    top.map()
    placed_on_map(p, top, BESIDE_FLIPPED, "remap popup")
    check(s.alive(), "remap popup: sway alive")
    s.close()


def case_nested():
    """Two levels of popups created before the window maps."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    p0 = Popup(c, top.xdg, BESIDE, "p0")
    answered_unmapped(p0, BESIDE_ASKED, "nested waiting popup p0")
    p1 = Popup(c, p0.xdg, NESTED, "p1")
    answered_unmapped(p1, NESTED_ASKED, "nested waiting popup p1")
    top.map()
    placed_on_map(p0, top, BESIDE_FLIPPED, "nested waiting popup p0")
    placed_on_map(p1, top, NESTED_FLIPPED, "nested waiting popup p1")
    t0, t1 = p0.after(top.mapped_at), p1.after(top.mapped_at)
    if t0 and t1:
        first0 = [w for w, g in p0.configures if w >= top.mapped_at and g == BESIDE_FLIPPED]
        first1 = [w for w, g in p1.configures if w >= top.mapped_at and g == NESTED_FLIPPED]
        check(bool(first0 and first1) and first0[0] <= first1[0],
              "nested waiting popups: parent placed first")
        x = WIN_X + t0[-1][0] + t1[-1][0]
        check(0 <= x and x + 100 <= 1280, f"nested waiting popups: p1 on the output (x={x})")
    check(s.alive(), "nested waiting popups: sway alive")
    s.close()


def case_second_output():
    """The window lives on the second output, the first one has the focus."""
    s = Session(outputs=2)
    c = s.client
    top = Toplevel(c, "probe-second")
    p = Popup(c, top.xdg, BESIDE, "p0")
    answered_unmapped(p, BESIDE_ASKED, "second-output popup")
    top.map()
    placed_on_map(p, top, BESIDE_FLIPPED, "second-output popup")
    ws = [w for w in json.loads(subprocess.run(["swaymsg", "-r", "-t", "get_workspaces"],
                                               env=s.env, capture_output=True,
                                               text=True).stdout) if w["focused"]]
    check(len(ws) == 1 and ws[0]["output"] == "HEADLESS-1",
          "second-output popup: the first output kept the focus")
    s.close()


def case_scratchpad():
    """Open a popup while the window is hidden in the scratchpad."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    top.map()
    s.cmd('[app_id="^probe$"] move scratchpad')
    c.roundtrip()
    p = Popup(c, top.xdg, BESIDE, "p0")
    c.wait(p.answered, ANSWER_WAIT)
    check(bool(p.done) and not p.configures,
          f"hidden-scratchpad popup: dismissed with popup_done ({p.describe(p.committed_at)})")
    if p.done:
        check(p.done[0] - p.committed_at <= ANSWER_WAIT,
              f"hidden-scratchpad popup: within {ANSWER_WAIT:.0f} s of its initial commit")
    c.wait(lambda: False, 0.3)
    check(not p.configures, "hidden-scratchpad popup: never configured")
    s.cmd('[app_id="^probe$"] scratchpad show')
    c.roundtrip()
    q = Popup(c, top.xdg, CENTRE, "p1")
    c.wait(q.answered, ANSWER_WAIT)
    check([g for _, g in q.configures] == [CENTRE_PLACED] and not q.done,
          f"popup after scratchpad show: configured ({q.describe(q.committed_at)})")
    check(s.alive(), "hidden-scratchpad popup: sway alive")
    s.close()


def case_destroyed():
    """Destroy waiting popups, and disconnect with one, before the window maps."""
    s = Session()
    c = s.client
    top = Toplevel(c, "probe")
    p0 = Popup(c, top.xdg, BESIDE, "p0")
    p1 = Popup(c, p0.xdg, NESTED, "p1")
    c.roundtrip()
    p1.destroy()
    p0.destroy()
    c.roundtrip()
    top.map()
    c.wait(lambda: False, 0.3)
    check(s.window("probe") is not None, "destroyed waiting popups: the window still maps")
    check(not p0.after(top.mapped_at) and not p1.after(top.mapped_at),
          "destroyed waiting popups: nothing sent for them after the map")
    c2 = Client(c.sock.getpeername())
    top2 = Toplevel(c2, "probe")
    Popup(c2, top2.xdg, BESIDE, "q0")
    c2.roundtrip()
    c2.sock.close()
    time.sleep(0.3)
    check(s.alive(), "client gone with a waiting popup: sway alive")
    s.close()


CASES = [case_visible, case_gtk_like, case_same_breath, case_remap, case_nested,
         case_second_output, case_scratchpad, case_destroyed]
for case in CASES:
    if ONLY and case.__name__ not in ONLY:
        continue
    print(f"== {case.__name__}: {case.__doc__.split(chr(10))[0]}", flush=True)
    try:
        case()
    except Exception as e:  # report and go on with the next case
        check(False, f"{case.__name__}: {type(e).__name__}: {e}")
sys.exit(1 if failures else 0)
