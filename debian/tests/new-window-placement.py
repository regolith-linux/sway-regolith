#!/usr/bin/python3
"""41-new-window-placement-like-i3: where a new window opens and whether it
takes the focus, as in i3 4.25: urgency for windows assigned to a hidden
workspace, workspace before output assignments, directional and current
output assignments, special workspace names in assign (which keep their
sway meaning), placement inside the last focused split of a background
workspace, no_focus versus the only window of
a workspace, and X11 windows mapped with _NET_WM_USER_TIME 0.

Every case runs in a fresh headless sway with two 1280x800 outputs side by
side (HEADLESS-1 with workspace 1 on the left, HEADLESS-2 with workspace 2 on
the right). X11 windows come from this script itself (--x11-window), Wayland
windows are foot terminals.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

BASE_CONFIG = """\
default_border normal
focus_follows_mouse no
mouse_warping none
output HEADLESS-1 mode --custom 1280x800 position 0 0
output HEADLESS-2 mode --custom 1280x800 position 1280 0
workspace 1 output HEADLESS-1
workspace 2 output HEADLESS-2
"""
RIGHT_OUTPUT = "HEADLESS-2"


def x11_window(name, user_time):
    """Map an X11 window with WM_CLASS and title NAME and keep it open."""
    from Xlib import X, Xatom, display

    conn = display.Display()
    screen = conn.screen()
    window = screen.root.create_window(
        0, 0, 300, 200, 0, screen.root_depth, X.InputOutput,
        X.CopyFromParent, background_pixel=screen.white_pixel,
        event_mask=X.StructureNotifyMask)
    window.set_wm_name(name)
    window.set_wm_class(name, name)
    if user_time is not None:
        window.change_property(conn.intern_atom("_NET_WM_USER_TIME"),
                               Xatom.CARDINAL, 32, [int(user_time)])
    conn.sync()
    window.map()
    conn.sync()
    while True:
        if conn.next_event().type == X.DestroyNotify:
            return


class Session:
    def __init__(self, extra_config):
        self.work = tempfile.mkdtemp(prefix="nwp-")
        self.env = dict(os.environ)
        run = os.path.join(self.work, "run")
        os.mkdir(run, 0o700)
        self.env.update(XDG_RUNTIME_DIR=run, WLR_BACKENDS="headless",
                        WLR_HEADLESS_OUTPUTS="2", WLR_LIBINPUT_NO_DEVICES="1",
                        WLR_RENDERER="pixman")
        for var in ("WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY"):
            self.env.pop(var, None)
        config = os.path.join(self.work, "config")
        with open(config, "w") as f:
            f.write(BASE_CONFIG + extra_config)
        self.log = open(os.path.join(self.work, "sway.log"), "w")
        self.sway = subprocess.Popen(["sway", "-c", config], env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self.clients = []
        for _ in range(100):
            time.sleep(0.1)
            entries = os.listdir(run)
            socks = [e for e in entries if e.startswith("sway-ipc.")]
            ways = [e for e in entries
                    if e.startswith("wayland-") and not e.endswith(".lock")]
            if socks and ways:
                self.env["SWAYSOCK"] = os.path.join(run, socks[0])
                self.env["WAYLAND_DISPLAY"] = ways[0]
                if subprocess.run(["swaymsg", "-t", "get_version"], env=self.env,
                                  capture_output=True).returncode == 0:
                    break
            if self.sway.poll() is not None:
                break
        else:
            self.fail_with_log("headless sway did not start")
        if self.sway.poll() is not None:
            self.fail_with_log("headless sway exited")
        self.display = None

    def fail_with_log(self, message):
        self.close()
        with open(os.path.join(self.work, "sway.log")) as f:
            sys.stdout.write(f.read()[-4000:])
        raise SystemExit("FAIL: " + message)

    def close(self):
        for client in self.clients:
            client.kill()
            client.wait()
        if self.sway.poll() is None:
            self.sway.terminate()
            try:
                self.sway.wait(10)
            except subprocess.TimeoutExpired:
                self.sway.kill()
                self.sway.wait()
        self.log.close()

    def cmd(self, command):
        out = subprocess.run(["swaymsg", "-r", command], env=self.env,
                             capture_output=True, text=True)
        replies = json.loads(out.stdout or "[]")
        if out.returncode != 0 or not all(r.get("success") for r in replies):
            self.fail_with_log("command failed: %s: %s" % (command, out.stdout))

    def tree(self):
        out = subprocess.run(["swaymsg", "-r", "-t", "get_tree"], env=self.env,
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def workspaces(self):
        out = subprocess.run(["swaymsg", "-r", "-t", "get_workspaces"],
                             env=self.env, capture_output=True, text=True,
                             check=True)
        return {ws["name"]: ws for ws in json.loads(out.stdout)}

    def x11_display(self):
        """The X display of sway's Xwayland, as sway exports it."""
        if self.display is None:
            path = os.path.join(self.work, "display")
            self.cmd("exec printf %%s \"$DISPLAY\" > %s" % path)
            for _ in range(100):
                if os.path.exists(path) and os.path.getsize(path):
                    break
                time.sleep(0.05)
            with open(path) as f:
                self.display = f.read()
            if not self.display:
                self.fail_with_log("sway did not export DISPLAY")
        return self.display

    def open_x11(self, name, user_time=None):
        env = dict(self.env, DISPLAY=self.x11_display())
        args = [sys.executable, os.path.abspath(__file__), "--x11-window", name]
        if user_time is not None:
            args.append(str(user_time))
        self.clients.append(subprocess.Popen(args, env=env))
        return self.wait_window(name)

    def open_wayland(self, name):
        self.clients.append(subprocess.Popen(
            ["foot", "--app-id", name, "sleep", "1000"], env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return self.wait_window(name)

    def wait_window(self, name):
        for _ in range(150):
            con = find_window(self.tree(), name)
            if con is not None:
                # Let the map settle (focus, urgency, criteria)
                time.sleep(0.3)
                return find_window(self.tree(), name)
            time.sleep(0.1)
        self.fail_with_log("window %s did not appear" % name)


def walk(node, parents=()):
    yield node, parents
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        yield from walk(child, parents + (node,))


def window_name(node):
    props = node.get("window_properties") or {}
    return node.get("app_id") or props.get("class")


def find_window(tree, name):
    for node, _ in walk(tree):
        if node.get("type") in ("con", "floating_con") and window_name(node) == name:
            return node
    return None


def workspace_of(tree, name):
    for node, parents in walk(tree):
        if node.get("type") in ("con", "floating_con") and window_name(node) == name:
            for parent in reversed(parents):
                if parent["type"] == "workspace":
                    return parent["name"]
    return None


def focused(tree):
    for node, _ in walk(tree):
        if node.get("focused"):
            return window_name(node) or "%s %s" % (node["type"], node["name"])
    return None


def layout(node):
    """Compact tiling layout: H[a V[b c]]"""
    if window_name(node):
        return window_name(node)
    letter = {"splith": "H", "splitv": "V", "tabbed": "T", "stacked": "S"}
    return "%s[%s]" % (letter.get(node["layout"], "?"),
                       " ".join(layout(child) for child in node["nodes"]))


def workspace_layout(tree, ws_name):
    for node, _ in walk(tree):
        if node.get("type") == "workspace" and node["name"] == ws_name:
            return layout(node)
    return None


FAILURES = []


def expect(what, got, want):
    if got == want:
        print("ok   %s: %r" % (what, got))
    else:
        print("FAIL %s: got %r, want %r" % (what, got, want))
        FAILURES.append(what)


def case_urgency():
    print("# assignment to a hidden workspace marks the window urgent")
    s = Session('assign [class="^Mail$"] workspace 5\n'
                'assign [class="^Shown$"] workspace 2\n')
    try:
        s.cmd("workspace 1")
        s.open_x11("Base")
        mail = s.open_x11("Mail")
        tree = s.tree()
        expect("Mail workspace", workspace_of(tree, "Mail"), "5")
        expect("Mail urgent", mail["urgent"], True)
        expect("workspace 5 urgent", s.workspaces()["5"]["urgent"], True)
        expect("focus stays", focused(tree), "Base")
        shown = s.open_x11("Shown")
        expect("Shown workspace", workspace_of(s.tree(), "Shown"), "2")
        expect("assigned to a shown workspace: not urgent", shown["urgent"], False)
        s.cmd('[class="^Mail$"] focus')
        # sway clears the urgency of a focused window after urgent_timeout
        # (500 ms by default)
        for _ in range(30):
            time.sleep(0.1)
            if not find_window(s.tree(), "Mail")["urgent"]:
                break
        expect("Mail urgency cleared on focus",
               find_window(s.tree(), "Mail")["urgent"], False)
    finally:
        s.close()


def case_workspace_then_output(order):
    print("# workspace and output assignment, %s line first" % order)
    lines = ['assign [class="^Both$"] workspace 7\n',
             'assign [class="^Both$"] output %s\n' % RIGHT_OUTPUT]
    if order == "output":
        lines.reverse()
    s = Session("".join(lines))
    try:
        s.cmd("workspace 1")
        s.open_x11("Base")
        both = s.open_x11("Both")
        expect("Both workspace", workspace_of(s.tree(), "Both"), "2")
        expect("Both urgent (workspace 7 was hidden)", both["urgent"], True)
        expect("emptied workspace 7 closed", "7" in s.workspaces(), False)
    finally:
        s.close()


def case_output_names():
    print("# assign ... output right|left|current")
    s = Session('assign [class="^R$"] output right\n'
                'assign [class="^L$"] output LEFT\n'
                'assign [class="^C$"] output current\n')
    try:
        s.cmd("workspace 1")
        s.open_x11("R")
        expect("right of HEADLESS-1", workspace_of(s.tree(), "R"), "2")
        s.open_x11("L")
        expect("left of HEADLESS-1 wraps to the far right",
               workspace_of(s.tree(), "L"), "2")
        s.open_x11("C")
        expect("current output", workspace_of(s.tree(), "C"), "1")
    finally:
        s.close()


def case_special_names():
    print("# assign ... next|back_and_forth keep their meaning from the workspace command")
    s = Session('assign [class="^T$"] next\n'
                'assign [class="^B$"] back_and_forth\n')
    try:
        s.cmd("workspace 3")
        s.open_x11("W3")
        s.cmd("workspace 1")
        s.open_x11("W1")
        s.open_x11("T")
        expect("next: the workspace after 1", workspace_of(s.tree(), "T"), "3")
        expect("no workspace called next", "next" in s.workspaces(), False)
        s.cmd("workspace 5")
        s.cmd("workspace 1")
        s.open_x11("B")
        expect("back_and_forth: the previous workspace, created again",
               workspace_of(s.tree(), "B"), "5")
        expect("no workspace called back_and_forth",
               "back_and_forth" in s.workspaces(), False)
    finally:
        s.close()


def case_background_split():
    print("# a window opened on a background workspace goes into its last focused split")
    s = Session('assign [class="^P$"] workspace 3\n')
    try:
        s.cmd("workspace 3")
        s.open_x11("A")
        s.open_x11("B")
        s.cmd("splitv")
        s.open_x11("C")
        s.cmd('[class="^B$"] focus')
        s.cmd("focus parent")
        s.cmd("workspace 1")
        s.open_x11("Base")
        expect("workspace 3 before", workspace_layout(s.tree(), "3"), "H[A V[B C]]")
        s.open_x11("P")
        expect("workspace 3 after", workspace_layout(s.tree(), "3"), "H[A V[B P C]]")
    finally:
        s.close()


def case_no_focus(ws_layout):
    print("# no_focus and the only window, workspace_layout %s" % ws_layout)
    s = Session("workspace_layout %s\n"
                'no_focus [app_id="^NF"]\nno_focus [class="^NX"]\n' % ws_layout)
    try:
        s.cmd("workspace 3")
        s.open_wayland("NF-wl")
        expect("only Wayland window focused", focused(s.tree()), "NF-wl")
        s.cmd("workspace 4")
        s.open_x11("NX")
        expect("only X11 window focused", focused(s.tree()), "NX")
        s.open_x11("NX2")
        expect("second window obeys no_focus", focused(s.tree()), "NX")
    finally:
        s.close()


def case_user_time():
    print("# X11 windows mapped with _NET_WM_USER_TIME 0")
    s = Session("")
    try:
        s.cmd("workspace 1")
        s.open_x11("F")
        s.open_x11("Z", user_time=0)
        expect("user time 0: focus stays", focused(s.tree()), "F")
        s.open_x11("U", user_time=1234)
        expect("user time 1234 takes focus", focused(s.tree()), "U")
        s.cmd("workspace 3")
        s.open_x11("Z3", user_time=0)
        expect("only window, user time 0: workspace keeps focus",
               focused(s.tree()), "workspace 3")
        s.cmd("focus child")
        expect("focus commands reach it", focused(s.tree()), "Z3")
    finally:
        s.close()


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--x11-window":
        x11_window(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
        return 0
    for tool in ("sway", "swaymsg", "foot", "Xwayland"):
        if shutil.which(tool) is None:
            raise SystemExit("FAIL: %s is missing" % tool)
    print("sway under test:", subprocess.run(["sway", "--version"],
                                             capture_output=True,
                                             text=True).stdout.strip())
    case_urgency()
    case_workspace_then_output("workspace")
    case_workspace_then_output("output")
    case_output_names()
    case_special_names()
    case_background_split()
    for ws_layout in ("default", "tabbed", "stacking"):
        case_no_focus(ws_layout)
    case_user_time()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
