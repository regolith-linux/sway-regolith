#!/usr/bin/python3
"""Checks of the xwayland-keyboard-grab autopkgtest (patch 49).

Each scenario runs a fresh sway nested in its own Xvfb through the wlroots
X11 backend, so that sway has a real keyboard driven with XTEST. An X11
client on sway's Xwayland maps a window and takes an active keyboard grab
(XGrabKeyboard) while a Wayland window (wev) has sway's focus. Bindings run
"nop <tag>" and are seen through the IPC binding event; wev logs the keys
the Wayland window receives.

  xwayland-keyboard-grab.py <work directory>

The X11 client runs as a child of this script ("--grabber <display>").
"""
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import traceback

from Xlib import X, display
from Xlib.ext import xtest

SWAY = os.environ.get("SWAY", "/usr/bin/sway")
RUN_COMMAND, SUBSCRIBE, GET_TREE = 0, 2, 4
EVENT_BINDING = 0x80000005
# X keycodes (evdev + 8): the same on the Xvfb, on sway's Xwayland and in
# wev's output
KC_A, KC_B, KC_Q, KC_W, KC_ESC, KC_SUPER = 38, 56, 24, 25, 9, 133

CONFIG = """
bindsym Mod4+q nop plain
bindsym --inhibited Mod4+w nop inhibited
bindsym --inhibited Mod4+Escape seat - shortcuts_inhibitor deactivate
"""

work = None
failures = []


def check(cond, what, detail=""):
    print(("ok   " if cond else "FAIL ") + what +
          (": " + str(detail) if detail != "" and not cond else ""),
          flush=True)
    if not cond:
        failures.append(what)


class Ipc:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.buf = b""

    def _read(self, n, timeout):
        end = time.monotonic() + timeout
        while len(self.buf) < n:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.sock], [], [], left)[0]:
                return None
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("sway closed the IPC socket")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout):
        head = self._read(14, timeout)
        if head is None:
            return None
        length, kind = struct.unpack("=II", head[6:])
        return kind, json.loads(self._read(length, 10))

    def request(self, kind, payload=""):
        data = payload.encode()
        self.sock.sendall(b"i3-ipc" + struct.pack("=II", len(data), kind) +
                          data)
        while True:
            msg = self.recv(10)
            if msg is None:
                raise TimeoutError("no IPC reply")
            if not msg[0] & 0x80000000:
                return msg[1]


def wait_for(pred, what, timeout=15):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise RuntimeError(what)
        time.sleep(0.05)


def find_node(node, pred):
    if pred(node):
        return node
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = find_node(child, pred)
        if found:
            return found
    return None


class Session:
    def __init__(self, config):
        self.dir = tempfile.mkdtemp(dir=work)
        self.procs = []
        self.display = self._xvfb()
        self.runtime = os.path.join(self.dir, "run")
        os.mkdir(self.runtime, 0o700)
        self.sock = os.path.join(self.dir, "ipc.sock")
        with open(os.path.join(self.dir, "config"), "w") as f:
            f.write(config)
        env = dict(os.environ, DISPLAY=self.display,
                   XDG_RUNTIME_DIR=self.runtime, SWAYSOCK=self.sock,
                   WLR_BACKENDS="x11", WLR_X11_OUTPUTS="1",
                   WLR_RENDERER="pixman", WLR_LIBINPUT_NO_DEVICES="1")
        env.pop("WAYLAND_DISPLAY", None)
        self.log = os.path.join(self.dir, "sway.log")
        sway = subprocess.Popen(
            [SWAY, "-c", os.path.join(self.dir, "config"), "-d"], env=env,
            stdout=open(self.log, "w"), stderr=subprocess.STDOUT)
        self.procs.append(sway)
        wait_for(lambda: os.path.exists(self.sock) or sway.poll() is not None,
                 "sway did not start", 30)
        if sway.poll() is not None:
            raise RuntimeError("sway exited")
        self.ipc = Ipc(self.sock)
        self.events = Ipc(self.sock)
        self.events.request(SUBSCRIBE, '["binding"]')

        # Keys come from XTEST on the Xvfb, into the X11 backend's window
        self.x = display.Display(self.display)
        root = self.x.screen().root
        wins = []

        def viewable():
            wins[:] = [c for c in root.query_tree().children
                       if c.get_attributes().map_state == X.IsViewable]
            return wins
        wait_for(viewable, "no sway window on the Xvfb", 30)
        xtest.fake_input(self.x, X.MotionNotify, x=640, y=400)
        wins[-1].set_input_focus(X.RevertToPointerRoot, X.CurrentTime)
        self.x.sync()

        # sway's own Xwayland display, as sway passes it to its children
        path = os.path.join(self.dir, "xwayland-display")
        self.command("exec echo \"$DISPLAY\" > " + path)
        wait_for(lambda: os.path.exists(path) and
                 open(path).read().endswith("\n"), "no DISPLAY from exec")
        self.xwayland = open(path).read().strip()
        self.sync()

    def _xvfb(self):
        r, w = os.pipe()
        self.procs.append(subprocess.Popen(
            ["Xvfb", "-displayfd", str(w), "-screen", "0", "1280x800x24",
             "-nolisten", "tcp", "-noreset"], pass_fds=(w,),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        os.close(w)
        num = b""
        end = time.monotonic() + 30
        while not num.endswith(b"\n") and time.monotonic() < end:
            if select.select([r], [], [], 1)[0]:
                chunk = os.read(r, 16)
                if not chunk:
                    break
                num += chunk
        os.close(r)
        return ":" + num.decode().strip()

    def sync(self):
        time.sleep(0.2)
        self.ipc.request(RUN_COMMAND, "nop sync")

    def command(self, cmd):
        reply = self.ipc.request(RUN_COMMAND, cmd)
        return all(r.get("success") for r in reply), reply

    def tap(self, *keycodes):
        for k in keycodes:
            xtest.fake_input(self.x, X.KeyPress, k)
        for k in reversed(keycodes):
            xtest.fake_input(self.x, X.KeyRelease, k)
        self.x.sync()

    def drain(self, timeout=0.3):
        out = []
        while True:
            msg = self.events.recv(timeout)
            if msg is None:
                return out
            out.append(msg)

    def fired(self):
        """The bindings that ran since the last call, "-" for none."""
        self.sync()
        tags = []
        for kind, body in self.drain():
            cmd = body.get("binding", {}).get("command", "")
            if kind == EVENT_BINDING and cmd != "nop sync":
                tags.append(cmd[4:] if cmd.startswith("nop ") else cmd)
        return ",".join(tags) or "-"

    def tree(self):
        return self.ipc.request(GET_TREE)

    def focused_app(self):
        node = find_node(self.tree(), lambda n: n.get("focused"))
        if not node:
            return None
        return node.get("app_id") or (node.get("window_properties") or
                                      {}).get("class") or node.get("name")

    def close(self):
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()

    def dump_log(self):
        with open(self.log) as f:
            print("".join(f.readlines()[-60:]))


class Wev:
    """A Wayland window logging the keys it receives."""

    def __init__(self, s):
        env = dict(os.environ, XDG_RUNTIME_DIR=s.runtime,
                   WAYLAND_DISPLAY="wayland-1")
        env.pop("DISPLAY", None)
        self.path = os.path.join(s.dir, "wev.log")
        s.procs.append(subprocess.Popen(
            ["stdbuf", "-oL", "wev", "-f", "wl_keyboard:key"], env=env,
            stdout=open(self.path, "w"), stderr=subprocess.STDOUT))
        wait_for(lambda: s.focused_app() == "wev", "wev did not get the focus")
        s.sync()
        self.s = s
        self.seen = 0

    def new_keys(self):
        """X keycodes (wev prints evdev + 8) of the keys pressed in wev since
        the last call."""
        self.s.sync()
        keys = []
        with open(self.path) as f:
            lines = [ln for ln in f if "key:" in ln and "state: 1" in ln]
        for ln in lines[self.seen:]:
            keys.append(int(ln.split("key: ")[2].split(";")[0]))
        self.seen = len(lines)
        return keys


def grabber_main(xdisplay):
    """The X11 client, in a process of its own (python-xlib cannot open a
    second display with extensions in one process). Reads commands on stdin
    and answers each with one JSON line."""
    d = display.Display(xdisplay)
    win = d.screen().root.create_window(
        0, 0, 300, 200, 0, d.screen().root_depth,
        # Painted on map, so that Xwayland commits a buffer
        background_pixel=d.screen().white_pixel,
        event_mask=X.KeyPressMask | X.KeyReleaseMask | X.StructureNotifyMask)
    win.set_wm_class("grabber", "Grabber")
    win.set_wm_name("grabber")
    win.map()
    d.sync()
    for line in sys.stdin:
        cmd = line.strip()
        reply = None
        if cmd == "grab":
            reply = win.grab_keyboard(False, X.GrabModeAsync,
                                      X.GrabModeAsync,
                                      X.CurrentTime) == X.GrabSuccess
        elif cmd == "ungrab":
            d.ungrab_keyboard(X.CurrentTime)
        elif cmd == "presses":
            d.sync()
            reply = []
            while d.pending_events():
                ev = d.next_event()
                if ev.type == X.KeyPress:
                    reply.append(ev.detail)
        d.sync()
        print(json.dumps(reply), flush=True)


class Grabber:
    """An X11 window on sway's Xwayland that can grab the keyboard."""

    def __init__(self, s):
        self.s = s
        # Now and then Xwayland's first commit of a new window reaches sway
        # before the window is associated with its surface, and the window
        # never maps; that is not what this test is about, so start the
        # client again.
        for attempt in range(3):
            self.proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--grabber",
                 s.xwayland], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                text=True)
            s.procs.append(self.proc)
            try:
                wait_for(lambda: s.focused_app() == "Grabber",
                         "the X11 window was not mapped and focused", 10)
                break
            except RuntimeError:
                if attempt == 2:
                    raise
                self.proc.kill()
                self.proc.wait()
        self.presses()

    def _ask(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("the X11 client exited")
        return json.loads(line)

    def grab(self):
        ok = self._ask("grab")
        self.s.sync()
        return ok

    def ungrab(self):
        self._ask("ungrab")
        self.s.sync()

    def presses(self):
        """X keycodes of the KeyPress events received since the last call."""
        self.s.sync()
        return self._ask("presses")


def scenario(name, config, body):
    s = Session(config)
    try:
        body(s)
    except Exception as e:
        traceback.print_exc()
        check(False, name + ": ran to the end", repr(e))
        s.dump_log()
    finally:
        s.close()


def grab_owns_keyboard(s):
    g = Grabber(s)
    w = Wev(s)
    s.drain()

    s.tap(KC_A)
    s.sync()
    got_x, got_w = g.presses(), w.new_keys()
    check(got_w == [KC_A] and got_x == [],
          "without a grab, a key goes to the focused Wayland window",
          "X11 %s, wev %s" % (got_x, got_w))
    check(g.grab(), "XGrabKeyboard succeeds")

    s.tap(KC_A)
    s.tap(KC_B)
    got_x, got_w = g.presses(), w.new_keys()
    check(got_x == [KC_A, KC_B] and got_w == [],
          "with the grab, keys go to the grabbing X11 window, not to the "
          "focused Wayland window", "X11 %s, wev %s" % (got_x, got_w))
    s.tap(KC_SUPER, KC_Q)
    fired, got_x = s.fired(), g.presses()
    check(fired == "-" and got_x == [KC_SUPER, KC_Q],
          "with the grab, a plain binding stays quiet and its keys reach the "
          "grabber", "fired %s, X11 %s" % (fired, got_x))
    s.tap(KC_SUPER, KC_W)
    fired, got_x = s.fired(), g.presses()
    check(fired == "inhibited" and got_x == [KC_SUPER],
          "with the grab, an --inhibited binding runs and only its modifier "
          "reaches the grabber", "fired %s, X11 %s" % (fired, got_x))
    check(s.focused_app() == "wev" and w.new_keys() == [],
          "sway's focus stays on the Wayland window", s.focused_app())

    s.tap(KC_SUPER, KC_ESC)
    fired = s.fired()
    s.tap(KC_A)
    got_x, got_w = g.presses(), w.new_keys()
    check(fired == "seat - shortcuts_inhibitor deactivate" and
          got_w == [KC_A] and got_x == [KC_SUPER],
          "the --inhibited escape binding gives the keyboard back to sway's "
          "focus", "fired %s, X11 %s, wev %s" % (fired, got_x, got_w))
    s.tap(KC_SUPER, KC_Q)
    check(s.fired() == "plain", "after deactivate, plain bindings run again")
    w.new_keys()

    ok, _ = s.command("seat - shortcuts_inhibitor activate")
    s.sync()
    s.tap(KC_A)
    got_x, got_w = g.presses(), w.new_keys()
    check(ok and got_x == [KC_A] and got_w == [],
          "seat activate puts the deactivated grab back into effect",
          "X11 %s, wev %s" % (got_x, got_w))

    g.ungrab()
    s.tap(KC_A)
    s.tap(KC_SUPER, KC_Q)
    fired, got_x, got_w = s.fired(), g.presses(), w.new_keys()
    check(fired == "plain" and got_x == [] and KC_A in got_w,
          "XUngrabKeyboard gives the keyboard and bindings back to sway",
          "fired %s, X11 %s, wev %s" % (fired, got_x, got_w))
    ok, _ = s.command("seat - shortcuts_inhibitor activate")
    check(not ok, "without a grab, seat activate is about Wayland "
          "inhibitors again (none here, so it fails)")


def seat_policy_disable(s):
    g = Grabber(s)
    w = Wev(s)
    s.drain()
    check(g.grab(), "XGrabKeyboard succeeds (seat shortcuts_inhibitor "
          "disable)")
    s.tap(KC_A)
    s.tap(KC_SUPER, KC_Q)
    fired, got_x, got_w = s.fired(), g.presses(), w.new_keys()
    check(fired == "plain" and got_x == [] and KC_A in got_w,
          "with seat shortcuts_inhibitor disable, the grab never takes the "
          "keyboard", "fired %s, X11 %s, wev %s" % (fired, got_x, got_w))


def hidden_window_ends_grab(s):
    g = Grabber(s)
    w = Wev(s)
    check(g.grab(), "XGrabKeyboard succeeds (window then moved away)")
    s.tap(KC_A)
    check(g.presses() == [KC_A], "the grab is in effect")
    ok, _ = s.command("[class=Grabber] move to workspace 2")
    s.sync()
    s.tap(KC_A)
    got_x, got_w = g.presses(), w.new_keys()
    check(ok and got_x == [] and KC_A in got_w,
          "moving the window to a hidden workspace ends the grab",
          "X11 %s, wev %s" % (got_x, got_w))
    s.command("[class=Grabber] move to workspace 1")
    s.command("[app_id=wev] focus")
    s.sync()
    s.tap(KC_A)
    got_x = g.presses()
    check(got_x == [], "bringing the window back does not restore the grab",
          "X11 %s" % got_x)


def registry_hides_manager(s):
    env = dict(os.environ, XDG_RUNTIME_DIR=s.runtime,
               WAYLAND_DISPLAY="wayland-1")
    out = subprocess.run(["wayland-info"], env=env, capture_output=True,
                         text=True, timeout=30).stdout
    check("wl_compositor" in out and
          "zwp_xwayland_keyboard_grab_manager_v1" not in out,
          "a Wayland client's registry does not list the Xwayland keyboard "
          "grab manager")


def main():
    try:
        scenario("grab", CONFIG, grab_owns_keyboard)
        scenario("seat disable",
                 CONFIG + "seat * shortcuts_inhibitor disable\n",
                 seat_policy_disable)
        scenario("hidden", CONFIG, hidden_window_ends_grab)
        scenario("registry", CONFIG, registry_hides_manager)
    except Exception as e:
        check(False, "probe ran to the end", repr(e))
    if failures:
        print("%d check(s) failed" % len(failures))
        sys.exit(1)


if __name__ == "__main__":
    if sys.argv[1] == "--grabber":
        grabber_main(sys.argv[2])
    else:
        work = sys.argv[1]
        main()
