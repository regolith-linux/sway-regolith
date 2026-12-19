#!/usr/bin/python3
"""Driver of the click-assist autopkgtest.

Runs headless sway sessions with a wev window covering the output and drives
the seat with a virtual pointer and a virtual keyboard, the way a mouse and a
keyboard would. Checks what wev receives (buttons, motion, keys), what
get_seats reports, and that commands with invalid values are refused. The
last session loads a configuration written for the per-keyboard mouse keys
options of earlier sway-regolith versions ("input type:keyboard mouse_keys
enabled"), which must keep working. Uses only the Python standard library:
the virtual devices speak the Wayland wire protocol directly.
"""
import array
import json
import os
import pty
import re
import socket
import struct
import subprocess
import sys
import threading
import time

WORK = sys.argv[1]
WIDTH, HEIGHT = 1280, 720
BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
# evdev codes of the keypad keys (pc105 keymap)
KEY = {"KP_7": 71, "KP_8": 72, "KP_9": 73, "KP_Subtract": 74, "KP_4": 75,
       "KP_5": 76, "KP_6": 77, "KP_Add": 78, "KP_1": 79, "KP_2": 80,
       "KP_3": 81, "KP_0": 82, "KP_Decimal": 83, "KP_Divide": 98,
       "KP_Multiply": 55, "a": 30}
MOD2 = 0x10  # Num Lock in the pc keymap
KEYMAP = b"""xkb_keymap {
    xkb_keycodes { include "evdev+aliases(qwerty)" };
    xkb_types { include "complete" };
    xkb_compat { include "complete" };
    xkb_symbols { include "pc+us+inet(evdev)" };
};
"""
failures = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


def wl_string(s):
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * ((4 - len(b) % 4) % 4)


def ms():
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


class VirtualInput:
    """zwlr_virtual_pointer_v1 and zwp_virtual_keyboard_v1, either optional."""

    def __init__(self, path, pointer=True, keyboard=True):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id, self.buf, self.globals = 2, b"", {}
        self.registry = self.new_id()
        self.send(1, 1, struct.pack("=I", self.registry))  # get_registry
        self.roundtrip()
        seat = self.bind("wl_seat", 1)
        self.ptr = self.kbd = None
        if pointer:
            manager = self.bind("zwlr_virtual_pointer_manager_v1", 1)
            self.ptr = self.new_id()
            self.send(manager, 0, struct.pack("=II", seat, self.ptr))
        if keyboard:
            manager = self.bind("zwp_virtual_keyboard_manager_v1", 1)
            self.kbd = self.new_id()
            self.send(manager, 0, struct.pack("=II", seat, self.kbd))
            fd = os.memfd_create("keymap")
            os.write(fd, KEYMAP + b"\0")
            self.send(self.kbd, 0, struct.pack("=II", 1, len(KEYMAP) + 1), fd)
            os.close(fd)
        self.roundtrip()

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
        for name, iface in self.globals.items():
            if iface == interface:
                new = self.new_id()
                self.send(self.registry, 0, struct.pack("=I", name) +
                          wl_string(interface) + struct.pack("=II", version, new))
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

    def move_to(self, x, y):
        self.send(self.ptr, 1, struct.pack("=IIIII", ms(), x, y, WIDTH, HEIGHT))
        self.send(self.ptr, 4)  # frame
        self.roundtrip()

    def move_by(self, dx, dy):
        self.send(self.ptr, 0, struct.pack("=Iii", ms(), dx * 256, dy * 256))
        self.send(self.ptr, 4)
        self.roundtrip()

    def button(self, name, pressed):
        self.send(self.ptr, 2, struct.pack("=III", ms(), BTN[name], int(pressed)))
        self.send(self.ptr, 4)
        self.roundtrip()

    def key(self, name, pressed):
        self.send(self.kbd, 1, struct.pack("=III", ms(), KEY[name], int(pressed)))
        self.roundtrip()

    def tap(self, name):
        self.key(name, True)
        self.key(name, False)

    def numlock(self, on):
        self.send(self.kbd, 2, struct.pack("=IIII", 0, 0, MOD2 if on else 0, 0))
        self.roundtrip()


class Wev:
    """wev on a pseudo-terminal (so that it flushes every line)."""

    def __init__(self, env):
        master, slave = pty.openpty()
        self.proc = subprocess.Popen(["wev"], env=env, stdin=subprocess.DEVNULL,
                                     stdout=slave, stderr=slave)
        os.close(slave)
        self.lines, self.lock = [], threading.Lock()
        threading.Thread(target=self.reader, args=(master,), daemon=True).start()

    def reader(self, fd):
        pending = b""
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return
            if not data:
                return
            pending += data
            *done, pending = pending.split(b"\n")
            with self.lock:
                self.lines.extend(line.decode(errors="replace") for line in done)

    def mark(self):
        time.sleep(0.15)  # let wev print what is in flight
        with self.lock:
            return len(self.lines)

    def since(self, mark):
        time.sleep(0.15)
        with self.lock:
            return self.lines[mark:]

    def buttons(self, mark):
        out = []
        for line in self.since(mark):
            m = re.search(r"button: \d+ \((\w+)\), state: \d \((\w+)\)", line)
            if m and "wl_pointer" in line:
                out.append(f"{m.group(1)} {m.group(2)}")
        return out

    def motions(self, mark):
        out = []
        for line in self.since(mark):
            m = re.search(r"wl_pointer\] (?:motion|enter).*x, y: ([-\d.]+), ([-\d.]+)", line)
            if m:
                out.append((float(m.group(1)), float(m.group(2))))
        return out

    def keysyms(self, mark):
        return re.findall(r"sym: (\w+)", "\n".join(self.since(mark)))


class Session:
    count = 0

    def __init__(self, lines, pointer=True):
        Session.count += 1
        self.dir = os.path.join(WORK, f"s{Session.count}")
        run = os.path.join(self.dir, "run")
        os.makedirs(run, 0o700)
        self.env = dict(os.environ, XDG_RUNTIME_DIR=run, WLR_HEADLESS_OUTPUTS="1")
        for var in ("WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY"):
            self.env.pop(var, None)
        self.config = os.path.join(self.dir, "config")
        with open(self.config, "w") as f:
            f.write("\n".join(["xwayland disable", "default_border none",
                               f"output * mode {WIDTH}x{HEIGHT}"] + lines) + "\n")
        self.log = open(os.path.join(self.dir, "sway.log"), "w")
        self.proc = subprocess.Popen(["sway", "-c", self.config], env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            socks = [s for s in os.listdir(run) if s.startswith("sway-ipc.")]
            displays = [s for s in os.listdir(run)
                        if s.startswith("wayland-") and not s.endswith(".lock")]
            if socks and displays:
                self.env["SWAYSOCK"] = os.path.join(run, socks[0])
                self.env["WAYLAND_DISPLAY"] = displays[0]
                if subprocess.run(["swaymsg", "-t", "get_version"], env=self.env,
                                  capture_output=True).returncode == 0:
                    break
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("sway did not start")
        if self.proc.poll() is not None:
            raise RuntimeError("sway exited")
        self.input = VirtualInput(os.path.join(run, self.env["WAYLAND_DISPLAY"]),
                                  pointer=pointer)
        self.wev = Wev(self.env)
        for _ in range(100):
            if "wev" in json.dumps(self.ipc("get_tree")):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("wev did not map")
        time.sleep(0.3)

    def ipc(self, kind, *args):
        out = subprocess.run(["swaymsg", "-r", "-t", kind, *args], env=self.env,
                             capture_output=True, text=True)
        try:
            return json.loads(out.stdout)
        except ValueError:
            return {"stdout": out.stdout, "stderr": out.stderr}

    def cmd(self, command):
        """Run a command; True when sway reports success."""
        reply = self.ipc("command", command)
        return isinstance(reply, list) and all(r.get("success") for r in reply)

    def seat(self):
        seats = self.ipc("get_seats")
        return seats[0] if isinstance(seats, list) and seats else {}

    def close(self):
        self.wev.proc.terminate()
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


def click(s):
    """press/release names of one click of button s"""
    return [f"{s} pressed", f"{s} released"]


def pointer_at(session, x, y):
    """Where wev last saw the pointer, compared with (x, y)."""
    m = session.wev.motions(0)
    return bool(m) and abs(m[-1][0] - x) < 0.5 and abs(m[-1][1] - y) < 0.5


DEFAULTS = {
    "secondary_click": "disabled", "secondary_click_delay": 1200,
    "hover_click": "disabled", "hover_click_delay": 1200,
    "hover_click_threshold": 10, "hover_click_mode": "window",
    "hover_click_type": "primary",
    "hover_click_gesture": {"single": "left", "double": "up", "drag": "down",
                            "secondary": "right"},
    "mouse_keys": "disabled", "mouse_keys_init_delay": 300,
    "mouse_keys_accel_time": 300, "mouse_keys_max_speed": 10,
    "mouse_keys_button": "primary",
}


def test_settings():
    s = Session([])
    try:
        seat = s.seat()
        check(all(seat.get(k) == v for k, v in DEFAULTS.items()),
              f"get_seats reports the defaults: "
              f"{dict((k, seat.get(k)) for k in DEFAULTS)}")
        valid = ["secondary_click enabled", "secondary_click_delay 500",
                 "hover_click_delay 700", "hover_click_threshold 0",
                 "hover_click_mode gesture", "hover_click_type drag",
                 "hover_click_gesture drag up", "mouse_keys_init_delay 0",
                 "mouse_keys_accel_time 50", "mouse_keys_max_speed 400"]
        check(all(s.cmd(f"seat seat0 {c}") for c in valid),
              "runtime seat commands with valid values succeed")
        seat = s.seat()
        check((seat.get("secondary_click"), seat.get("secondary_click_delay"),
               seat.get("hover_click_delay"), seat.get("hover_click_threshold"),
               seat.get("hover_click_mode"), seat.get("hover_click_type"),
               seat.get("hover_click_gesture", {}).get("drag"),
               seat.get("mouse_keys_init_delay"), seat.get("mouse_keys_accel_time"),
               seat.get("mouse_keys_max_speed")) ==
              ("enabled", 500, 700, 0, "gesture", "drag", "up", 0, 50, 400),
              "get_seats reports the new values")
        invalid = ["secondary_click on", "secondary_click_delay 0",
                   "hover_click_delay -5", "hover_click_delay 12ms",
                   "hover_click_threshold -1", "hover_click_mode dwell",
                   "hover_click_type triple", "hover_click_gesture single sideways",
                   "hover_click_gesture tap left", "mouse_keys yes",
                   "mouse_keys_init_delay -1", "mouse_keys_accel_time 0",
                   "mouse_keys_max_speed 0", "hover_click_delay 99999999999"]
        refused = [c for c in invalid if not s.cmd(f"seat seat0 {c}")]
        check(refused == invalid, f"invalid values are refused "
              f"(accepted: {sorted(set(invalid) - set(refused))})")
        check(s.seat().get("hover_click_delay") == 700 and
              s.seat().get("mouse_keys_max_speed") == 400,
              "a refused command leaves the previous value")
        s.cmd("reload")
        time.sleep(0.5)
        seat = s.seat()
        check(seat.get("secondary_click") == "disabled" and
              seat.get("hover_click_delay") == 1200 and
              seat.get("mouse_keys_max_speed") == 10,
              "reload restores the values of the configuration file")
    finally:
        s.close()


def test_secondary_click():
    s = Session(["seat * secondary_click enabled", "seat * secondary_click_delay 400"])
    try:
        s.input.move_to(400, 300)
        m = s.wev.mark()
        s.input.button("left", True)
        time.sleep(0.8)
        s.input.button("left", False)
        got = s.wev.buttons(m)
        check(got == click("left") + click("right"),
              f"holding the primary button past the delay adds a secondary click: {got}")

        m = s.wev.mark()
        s.input.button("left", True)
        time.sleep(0.1)
        s.input.button("left", False)
        time.sleep(0.6)
        got = s.wev.buttons(m)
        check(got == click("left"), f"a short press is an ordinary click: {got}")

        m = s.wev.mark()
        s.input.button("left", True)
        time.sleep(0.1)
        s.input.move_by(40, 0)
        time.sleep(0.7)
        s.input.button("left", False)
        got = s.wev.buttons(m)
        check(got == click("left"), f"moving past the threshold cancels it: {got}")

        m = s.wev.mark()
        s.input.button("left", True)
        time.sleep(0.6)
        s.input.button("middle", True)
        s.input.button("middle", False)
        s.input.button("left", False)
        got = s.wev.buttons(m)
        check(got == ["left pressed"] + click("middle") + ["left released"],
              f"pressing another button cancels an armed secondary click: {got}")

        m = s.wev.mark()
        s.cmd("seat * secondary_click disabled")
        s.input.button("left", True)
        time.sleep(0.6)
        s.input.button("left", False)
        got = s.wev.buttons(m)
        check(got == click("left"), f"disabled, holding is an ordinary click: {got}")
    finally:
        s.close()


def test_hover_window():
    s = Session(["seat * hover_click_delay 400"])
    try:
        s.input.move_to(600, 300)
        time.sleep(0.2)
        s.cmd("seat * hover_click enabled")
        m = s.wev.mark()
        s.input.move_by(20, 0)
        time.sleep(1.2)
        got = s.wev.buttons(m)
        check(got == click("left"),
              f"resting performs one primary click, and only one: {got}")

        m = s.wev.mark()
        s.input.move_by(3, 0)
        time.sleep(1.0)
        got = s.wev.buttons(m)
        check(got == click("left"), f"moving within the threshold and resting again "
              f"clicks again: {got}")

        s.cmd("seat * hover_click_type secondary")
        m = s.wev.mark()
        s.input.move_by(30, 0)
        time.sleep(1.0)
        got = s.wev.buttons(m)
        check(got == click("right") and s.seat().get("hover_click_type") == "primary",
              f"a secondary hover click, then the type is primary again: {got}")

        s.cmd("seat * hover_click_type double")
        m = s.wev.mark()
        s.input.move_by(30, 0)
        time.sleep(1.0)
        got = s.wev.buttons(m)
        check(got == click("left") * 2, f"a double hover click: {got}")

        s.cmd("seat * hover_click_type drag")
        m = s.wev.mark()
        s.input.move_by(-200, 0)
        time.sleep(1.0)
        first = s.wev.buttons(m)
        mid_type = s.seat().get("hover_click_type")
        s.input.move_by(150, 50)
        time.sleep(1.0)
        got = s.wev.buttons(m)
        check(first == ["left pressed"] and mid_type == "drag" and
              got == click("left") and s.seat().get("hover_click_type") == "primary",
              f"drag: one hover presses, the next releases ({first} then {got})")

        m = s.wev.mark()
        s.input.button("left", True)
        s.input.move_by(30, 0)
        time.sleep(1.0)
        s.input.button("left", False)
        got = s.wev.buttons(m)
        check(got == click("left"), f"no hover starts while a button is held: {got}")

        m = s.wev.mark()
        s.input.move_by(30, 0)
        time.sleep(0.25)
        s.cmd("seat * hover_click disabled")
        time.sleep(0.8)
        got = s.wev.buttons(m)
        check(got == [], f"disabling hover click cancels a pending one: {got}")
    finally:
        s.close()


def test_hover_gesture():
    s = Session(["seat * hover_click_delay 500", "seat * hover_click_mode gesture"])
    try:
        s.input.move_to(500, 400)
        time.sleep(0.2)
        s.cmd("seat * hover_click enabled")
        s.input.move_by(10, 0)  # rest point (510, 400)
        m = s.wev.mark()
        time.sleep(0.8)  # 100 ms rest check + 500 ms delay: the gesture runs
        s.input.move_by(60, 5)
        time.sleep(0.8)
        got = s.wev.buttons(m)
        check(got == click("right"), f"a rightwards gesture is a secondary click: {got}")
        check(pointer_at(s, 510, 400), "the pointer returns to the resting point: "
              f"{s.wev.motions(0)[-1:]}")

        time.sleep(0.6)  # the cooldown ends
        m = s.wev.mark()
        s.input.move_by(5, 0)
        time.sleep(0.8)
        s.input.move_by(0, -60)
        time.sleep(0.8)
        got = s.wev.buttons(m)
        check(got == click("left") * 2, f"an upwards gesture is a double click: {got}")

        time.sleep(0.6)
        m = s.wev.mark()
        s.input.move_by(5, 0)
        time.sleep(1.5)
        got = s.wev.buttons(m)
        check(got == [], f"no motion during the gesture period: no click: {got}")
    finally:
        s.close()


def test_mouse_keys():
    s = Session(["bindsym KP_Right exec touch " + os.path.join(WORK, "kp-binding"),
                 "seat * mouse_keys_max_speed 1000", "seat * mouse_keys_accel_time 1"])
    try:
        s.input.move_to(300, 100)
        s.cmd("seat * mouse_keys enabled")
        time.sleep(0.2)
        m = s.wev.mark()
        s.input.tap("KP_6")
        time.sleep(0.2)
        got = s.wev.motions(m)
        check(got == [(301.0, 100.0)], f"a keypad 6 tap moves one pixel right: {got}")
        check(s.wev.keysyms(m) == [], "the key reaches neither the client ...")
        check(not os.path.exists(os.path.join(WORK, "kp-binding")),
              "... nor the KP_Right binding")

        m = s.wev.mark()
        s.input.key("KP_2", True)
        time.sleep(0.75)  # 1 px, then after 300 ms about 100 px per 100 ms
        s.input.key("KP_2", False)
        time.sleep(0.3)
        got = s.wev.motions(m)
        dy = got[-1][1] - 100 if got else 0
        check(got and got[0] == (301.0, 101.0) and 200 <= dy <= 610,
              f"holding keypad 2 moves down, accelerating: {got[:1]} ... {got[-1:]}")

        s.input.move_to(640, 360)
        m = s.wev.mark()
        s.input.tap("KP_5")
        s.input.tap("KP_Subtract")
        btn = s.seat().get("mouse_keys_button")
        s.input.tap("KP_5")
        s.input.tap("KP_Multiply")
        s.input.tap("KP_Add")
        s.input.tap("KP_Divide")
        s.input.tap("KP_0")
        s.input.tap("KP_Decimal")
        got = s.wev.buttons(m)
        check(got == click("left") + click("right") + click("middle") * 2 +
              click("left") and btn == "secondary",
              f"keypad 5, -, *, +, / , 0 and . click and select buttons: {got}")

        # sway also matches bindings on the keysym without modifiers, so the
        # KP_Right binding would take keypad 6 with Num Lock on
        binding = "KP_Right exec touch " + os.path.join(WORK, "kp-binding")
        s.cmd("unbindsym " + binding)
        s.input.numlock(True)
        m = s.wev.mark()
        s.input.tap("KP_6")
        time.sleep(0.2)
        check(set(s.wev.keysyms(m)) == {"KP_6"} and s.wev.motions(m) == [],
              f"with Num Lock on the key is typed: {s.wev.keysyms(m)}")
        s.input.numlock(False)
        s.cmd("bindsym " + binding)

        # keypad press and release combined with the secondary click
        s.cmd("seat * secondary_click enabled")
        s.cmd("seat * secondary_click_delay 300")
        m = s.wev.mark()
        s.input.tap("KP_0")
        time.sleep(0.6)
        s.input.tap("KP_Decimal")
        got = s.wev.buttons(m)
        check(got == click("left") + click("right"),
              f"a long keypad press yields the secondary click: {got}")
        s.cmd("seat * secondary_click disabled")

        m = s.wev.mark()
        s.input.tap("KP_0")
        s.cmd("seat * mouse_keys disabled")
        time.sleep(0.2)
        got = s.wev.buttons(m)
        check(got == click("left"), f"disabling mouse keys releases its buttons: {got}")
        m = s.wev.mark()
        s.input.tap("KP_6")
        time.sleep(0.3)
        check(os.path.exists(os.path.join(WORK, "kp-binding")) and
              s.wev.motions(m) == [], "disabled, the KP_Right binding runs again")
    finally:
        s.close()


def test_capability():
    s = Session([], pointer=False)
    try:
        before = s.seat().get("capabilities")
        s.cmd("seat * mouse_keys enabled")
        during = s.seat().get("capabilities")
        s.cmd("seat * mouse_keys disabled")
        after = s.seat().get("capabilities")
        check((before & 1, during & 1, after & 1) == (0, 1, 0),
              f"mouse keys gives a seat without pointer device a pointer: "
              f"{before}, {during}, {after}")
    finally:
        s.close()


def test_input_aliases():
    """A configuration written for the per-keyboard mouse keys options."""
    lines = ["input type:keyboard sticky_keys enabled",
             "input type:keyboard mouse_keys enabled",
             "input type:keyboard mouse_keys_init_delay 200"]
    cfg = os.path.join(WORK, "old-config")
    with open(cfg, "w") as f:
        f.write("\n".join(lines) + "\n")
    out = subprocess.run(["sway", "-C", "-c", cfg], capture_output=True, text=True)
    check(out.returncode == 0 and "rror" not in out.stdout + out.stderr,
          f"sway -C accepts the old input options ({out.returncode})")

    s = Session(lines)
    try:
        seat = s.seat()
        check((seat.get("mouse_keys"), seat.get("mouse_keys_init_delay"),
               seat.get("mouse_keys_accel_time"), seat.get("mouse_keys_max_speed")) ==
              ("enabled", 200, 300, 1000),
              "the input options enable mouse keys on the seat, with the old "
              f"default speed: {[seat.get(k) for k in DEFAULTS if 'mouse' in k]}")
        kbd = [d for d in s.ipc("get_inputs") if d.get("type") == "keyboard"]
        check(kbd and all(d.get("sticky_keys") is True for d in kbd),
              "sticky keys stays a keyboard option")
        s.input.move_to(300, 300)
        m = s.wev.mark()
        s.input.key("KP_6", True)
        time.sleep(0.6)
        s.input.key("KP_6", False)
        time.sleep(0.2)
        got = s.wev.motions(m)
        check(got and got[-1][0] > 302 and s.wev.keysyms(m) == [],
              f"the keypad moves the pointer: {got[:1]} ... {got[-1:]}")

        ok = all(s.cmd(f"input type:keyboard {c}") for c in
                 ["mouse_keys_accel_time 0", "mouse_keys_max_speed 500"])
        seat = s.seat()
        check(ok and seat.get("mouse_keys_accel_time") == 1 and
              seat.get("mouse_keys_max_speed") == 500,
              "runtime input options change the seat (accel time 0 counts as 1)")
        check(not s.cmd("input type:keyboard mouse_keys_max_speed 0") and
              not s.cmd("input type:keyboard mouse_keys sometimes"),
              "invalid input option values are refused")

        s.cmd("input type:keyboard mouse_keys disabled")
        check(s.seat().get("mouse_keys") == "disabled", "the input option disables it")
        s.cmd("seat seat0 mouse_keys enabled")
        s.cmd("input type:keyboard mouse_keys disabled")
        seat = s.seat()
        check(seat.get("mouse_keys") == "enabled" and
              seat.get("mouse_keys_max_speed") == 500,
              "a seat setting takes precedence over the input option")
        s.cmd("reload")
        time.sleep(0.5)
        seat = s.seat()
        check((seat.get("mouse_keys"), seat.get("mouse_keys_init_delay"),
               seat.get("mouse_keys_max_speed")) == ("enabled", 200, 1000),
              "reload applies the configuration file's input options again")
    finally:
        s.close()


TESTS = [test_settings, test_secondary_click, test_hover_window,
         test_hover_gesture, test_mouse_keys, test_capability, test_input_aliases]
for test in TESTS:
    print(f"== {test.__name__}", flush=True)
    try:
        test()
    except Exception as e:  # report and carry on with the next group
        check(False, f"{test.__name__} raised {type(e).__name__}: {e}")
print(f"{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
