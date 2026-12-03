#!/usr/bin/python3
"""Driver of the swaybar-tray-menu-keyboard autopkgtest.

"swaybar-tray-menu-keyboard.py item LOG" runs a tray application: a
StatusNotifierItem with a com.canonical.dbusmenu menu that writes every
Event and AboutToShow call it receives to LOG, one per line. SIGUSR1 makes
it insert an entry at the top of its menu and announce the new layout.

"swaybar-tray-menu-keyboard.py WORK" runs the checks against the headless
sway that the shell wrapper started. A wev window holds the focus and logs
the keys it receives; vinput (built by the wrapper) is the pointer and the
keyboard. Each check opens the menu with a right click on the tray icon.
"""
import json
import os
import signal
import subprocess
import sys
import time
import warnings

import gi

# Recent PyGObject deprecates register_object and unix_signal_add, whose
# replacements older releases lack
warnings.simplefilter("ignore", DeprecationWarning)

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

OUTPUT_W, OUTPUT_H = 1280, 800
# The only tray icon sits at the right end of the top bar
ICON_X, ICON_Y = OUTPUT_W - 12, 8
BTN_LEFT, BTN_RIGHT = 272, 273

ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg type="i"/><arg type="i"/></method>
    <method name="Activate"><arg type="i"/><arg type="i"/></method>
    <method name="SecondaryActivate"><arg type="i"/><arg type="i"/></method>
    <method name="Scroll"><arg type="i"/><arg type="s"/></method>
  </interface>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" direction="in"/><arg type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/>
      <arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})"/><arg type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemActivationRequested">
      <arg type="i"/><arg type="u"/>
    </signal>
  </interface>
</node>
"""

# The menu: id -> (properties, children). Selectable, top to bottom:
# 1 Open, 5 Settings (submenu: 51 Network, 52 Sound), 6 Charlie, 7 Quit.
MENU = {
    0: ({"children-display": "submenu"}, [1, 2, 3, 4, 5, 6, 7]),
    1: ({"label": "_Open"}, []),
    2: ({"type": "separator"}, []),
    3: ({"label": "_Disabled", "enabled": False}, []),
    4: ({"label": "_Hidden", "visible": False}, []),
    5: ({"label": "_Settings", "children-display": "submenu"}, [51, 52]),
    6: ({"label": "_Charlie"}, []),
    7: ({"label": "_Quit"}, []),
    51: ({"label": "_Network"}, []),
    52: ({"label": "S_ound"}, []),
    8: ({"label": "_Inserted"}, []),
}


def run_item(log_path):
    log = open(log_path, "a", buffering=1)
    revision = [1]

    def variant(value):
        if isinstance(value, bool):
            return GLib.Variant("b", value)
        return GLib.Variant("s", value)

    def node(item_id):
        props, children = MENU[item_id]
        return (item_id, {k: variant(v) for k, v in props.items()},
                [GLib.Variant("(ia{sv}av)", node(c)) for c in children])

    def item_property(conn, sender, path, iface, prop):
        if iface == "org.kde.StatusNotifierItem":
            red = bytes([255, 255, 0, 0]) * 16 * 16
            return {
                "Category": GLib.Variant("s", "ApplicationStatus"),
                "Id": GLib.Variant("s", "tray-menu-keyboard"),
                "Title": GLib.Variant("s", "tray-menu-keyboard"),
                "Status": GLib.Variant("s", "Active"),
                "IconName": GLib.Variant("s", ""),
                "IconPixmap": GLib.Variant("a(iiay)", [(16, 16, red)]),
                "ItemIsMenu": GLib.Variant("b", False),
                "Menu": GLib.Variant("o", "/Menu"),
            }[prop]
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }[prop]

    def method(conn, sender, path, iface, name, args, invocation):
        args = args.unpack()
        if name == "GetLayout":
            invocation.return_value(GLib.Variant(
                "(u(ia{sv}av))", (revision[0], node(args[0]))))
        elif name == "GetGroupProperties":
            invocation.return_value(GLib.Variant("(a(ia{sv}))", ([
                (i, {k: variant(v) for k, v in MENU[i][0].items()})
                for i in args[0] if i in MENU],)))
        elif name == "GetProperty":
            invocation.return_value(GLib.Variant(
                "(v)", (variant(MENU[args[0]][0].get(args[1], "")),)))
        elif name == "Event":
            log.write("Event %d %s\n" % (args[0], args[1]))
            invocation.return_value(None)
        elif name == "EventGroup":
            for event in args[0]:
                log.write("Event %d %s\n" % (event[0], event[1]))
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif name == "AboutToShow":
            log.write("AboutToShow %d\n" % args[0])
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif name == "AboutToShowGroup":
            for item_id in args[0]:
                log.write("AboutToShow %d\n" % item_id)
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            log.write("Method %s\n" % name)
            invocation.return_value(None)

    conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    info = Gio.DBusNodeInfo.new_for_xml(ITEM_XML)
    conn.register_object("/StatusNotifierItem", info.interfaces[0], method,
                         item_property, None)
    conn.register_object("/Menu", info.interfaces[1], method, item_property,
                         None)
    name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
    conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                   "org.freedesktop.DBus", "RequestName",
                   GLib.Variant("(su)", (name, 4)), None,
                   Gio.DBusCallFlags.NONE, -1, None)

    def register():
        try:
            conn.call_sync("org.kde.StatusNotifierWatcher",
                           "/StatusNotifierWatcher",
                           "org.kde.StatusNotifierWatcher",
                           "RegisterStatusNotifierItem",
                           GLib.Variant("(s)", (name,)), None,
                           Gio.DBusCallFlags.NONE, 1000, None)
            log.write("Registered\n")
            return False
        except GLib.Error:
            return True  # the bar's watcher is not up yet

    def insert_entry():
        MENU[0][1].insert(0, 8)
        revision[0] += 1
        conn.emit_signal(None, "/Menu", "com.canonical.dbusmenu",
                         "LayoutUpdated", GLib.Variant("(ui)", (revision[0], 0)))
        log.write("Inserted\n")
        return True

    GLib.timeout_add(200, register)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, insert_entry)
    GLib.MainLoop().run()


class Driver:
    def __init__(self, work):
        self.work = work
        self.failures = []
        self.events = os.path.join(work, "tray-events.log")
        self.keys = os.path.join(work, "wev.log")
        self.item = subprocess.Popen(
            [sys.executable, __file__, "item", self.events])
        self.wev = subprocess.Popen(
            ["stdbuf", "-oL", "wev", "-f", "wl_keyboard:key"],
            stdout=open(self.keys, "w"), stderr=subprocess.DEVNULL)
        self.vinput = subprocess.Popen(
            [os.path.join(work, "vinput")], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True)
        if self.vinput.stdout.readline().strip() != "READY":
            sys.exit("FAIL vinput did not start")
        self.wait_for(lambda: "Registered" in self.read(self.events),
                      "the tray application registered")
        self.wait_for(self.wev_focused, "the wev window has the focus")

    def stop(self):
        for proc in (self.vinput, self.wev, self.item):
            proc.kill()
            proc.wait()

    def check(self, cond, what):
        print(("ok   " if cond else "FAIL ") + what, flush=True)
        if not cond:
            self.failures.append(what)
        return cond

    @staticmethod
    def read(path):
        try:
            with open(path) as handle:
                return handle.read()
        except FileNotFoundError:
            return ""

    def wait_for(self, cond, what, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.05)
        sys.exit("FAIL timed out waiting until " + what)

    def wev_focused(self):
        tree = subprocess.run(["swaymsg", "-t", "get_tree"],
                              capture_output=True, text=True).stdout

        def focused(node):
            if node.get("focused"):
                return node
            for child in node.get("nodes", []) + node.get("floating_nodes", []):
                found = focused(child)
                if found:
                    return found
            return None

        node = focused(json.loads(tree)) if tree else None
        return bool(node) and node.get("app_id") == "wev"

    def command(self, line):
        self.vinput.stdin.write(line + "\n")
        self.vinput.stdin.flush()
        answer = self.vinput.stdout.readline().strip()
        if answer != "OK":
            sys.exit("FAIL vinput refused %r" % line)

    def click(self, x, y, button):
        self.command("move %d %d %d %d" % (x, y, OUTPUT_W, OUTPUT_H))
        time.sleep(0.1)
        self.command("button %d 1" % button)
        self.command("button %d 0" % button)

    def tap(self, *syms, settle=0.3):
        for sym in syms:
            self.command("key %s 1" % sym)
            self.command("key %s 0" % sym)
        time.sleep(settle)

    def tray_lines(self):
        return self.read(self.events).splitlines()

    def key_lines(self):
        return [line for line in self.read(self.keys).splitlines()
                if "key:" in line and "state: 1" in line]

    def open_menu(self):
        """Right-click the icon until the menu reports that it opened."""
        for _ in range(20):
            mark = len(self.tray_lines())
            self.click(ICON_X, ICON_Y, BTN_RIGHT)
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                if "Event 0 opened" in self.tray_lines()[mark:]:
                    time.sleep(0.3)
                    return len(self.tray_lines())
                time.sleep(0.05)
        sys.exit("FAIL the tray menu did not open")

    def dismiss(self):
        """Close whatever is open with a click on the desktop."""
        if self.menu_open():
            self.click(OUTPUT_W // 2, OUTPUT_H // 2, BTN_LEFT)
            time.sleep(0.4)

    def menu_open(self):
        lines = self.tray_lines()
        opened = [i for i, l in enumerate(lines) if l == "Event 0 opened"]
        closed = [i for i, l in enumerate(lines) if l == "Event 0 closed"]
        return bool(opened) and (not closed or closed[-1] < opened[-1])

    def since(self, mark):
        return [l for l in self.tray_lines()[mark:] if not l.startswith("Inserted")]

    @staticmethod
    def screenshot():
        return subprocess.run(["grim", "-t", "ppm", "-"], check=True,
                              capture_output=True).stdout

    def keys_reach_window(self, sym, what):
        before = len(self.key_lines())
        self.tap(sym, settle=0.5)
        return self.check(len(self.key_lines()) == before + 1, what)


def run_checks(work):
    d = Driver(work)
    try:
        # The bar never takes the keyboard while no menu is open
        d.click(OUTPUT_W // 2, ICON_Y, BTN_LEFT)
        d.click(30, ICON_Y, BTN_LEFT)
        time.sleep(0.3)
        d.keys_reach_window("a", "with no menu open, clicks on the bar leave the keyboard with the window")

        # A freshly opened menu owns the keyboard. Up selects the last entry,
        # Return activates it and closes the menu, and typing reaches the
        # window again without a click.
        keys = len(d.key_lines())
        mark = d.open_menu()
        d.tap("Up", "Return", settle=0.6)
        d.check(d.since(mark) == ["Event 7 hovered", "Event 7 clicked",
                                  "Event 0 closed"],
                "Up then Return activates the last entry: %s" % d.since(mark))
        d.check(len(d.key_lines()) == keys, "no key reached the window while the menu was open")
        d.keys_reach_window("b", "after a keyboard activation, typing reaches the window")
        d.dismiss()

        # Down steps over the separator and the disabled and hidden
        # entries, wrapping at the end; Escape dismisses the menu.
        mark = d.open_menu()
        d.tap("Down", "Down", "Down", "Down", "Down")
        d.check(d.since(mark) == ["Event %d hovered" % i for i in (1, 5, 6, 7, 1)],
                "Down skips unselectable entries and wraps: %s" % d.since(mark))
        mark = len(d.tray_lines())
        d.tap("Escape", settle=0.5)
        d.check(d.since(mark) == ["Event 0 closed"], "Escape dismisses the menu: %s" % d.since(mark))
        d.keys_reach_window("c", "after Escape, typing reaches the window")
        d.dismiss()

        # The menu shows every highlight change, even of keys pressed in
        # quick succession: two quick Down presses look like two slow ones,
        # which differ from a single one.
        d.open_menu()
        d.tap("Down", settle=0.5)
        one = d.screenshot()
        d.tap("Down", settle=0.5)
        slow = d.screenshot()
        d.tap("Escape", settle=0.5)
        d.dismiss()
        d.open_menu()
        d.tap("Down", "Down", settle=0.5)
        quick = d.screenshot()
        d.check(one != slow, "the highlight moves on screen")
        d.check(quick == slow, "two quick Down presses are both shown")
        d.tap("Escape", settle=0.5)
        d.dismiss()

        # Submenus: Right opens one (without clicked) and highlights its
        # first entry, Left closes just that level, Return opens it the way
        # a click does, Escape closes one level at a time.
        mark = d.open_menu()
        d.tap("Down", "Down", "Right", settle=0.6)
        d.check(d.since(mark) == ["Event 1 hovered", "Event 5 hovered",
                                  "AboutToShow 5", "Event 5 opened",
                                  "Event 51 hovered"],
                "Right opens the submenu: %s" % d.since(mark))
        mark = len(d.tray_lines())
        d.tap("Down", "Left", "Return", settle=0.6)
        d.check(d.since(mark) == ["Event 52 hovered", "Event 5 closed",
                                  "Event 5 clicked", "AboutToShow 5",
                                  "Event 5 opened", "Event 51 hovered"],
                "Left closes the submenu, Return reopens it: %s" % d.since(mark))
        mark = len(d.tray_lines())
        d.tap("Escape", "Escape", settle=0.5)
        d.check(d.since(mark) == ["Event 5 closed", "Event 0 closed"],
                "Escape closes one level per press: %s" % d.since(mark))
        d.dismiss()

        # Access keys, case-insensitive; Ctrl turns keys off.
        mark = d.open_menu()
        d.command("key Control_L 1")
        d.tap("Down", "c")
        d.command("key Control_L 0")
        d.check(d.since(mark) == [], "keys do nothing while Ctrl is held: %s" % d.since(mark))
        d.command("key Shift_L 1")
        d.tap("C", settle=0.6)
        d.command("key Shift_L 0")
        d.check(d.since(mark) == ["Event 6 hovered", "Event 6 clicked",
                                  "Event 0 closed"],
                "Shift+C activates the entry with the access key c: %s" % d.since(mark))
        d.dismiss()

        # Holding Down repeats at the configured delay (300 ms) and rate
        # (20 per second); other keys do not repeat.
        mark = d.open_menu()
        d.command("key Down 1")
        time.sleep(1.0)
        d.command("key Down 0")
        time.sleep(0.3)
        hovered = [l for l in d.since(mark) if l.endswith("hovered")]
        d.check(len(hovered) >= 6, "holding Down for 1 s steps %d times" % len(hovered))
        d.dismiss()

        # A live layout update keeps the menu open and the highlight on its
        # entry, even though an entry was inserted above it.
        mark = d.open_menu()
        d.tap("Down")
        d.item.send_signal(signal.SIGUSR1)
        d.wait_for(lambda: "Inserted" in d.read(d.events), "the menu changed")
        time.sleep(0.6)
        d.tap("Return", settle=0.6)
        d.check(d.since(mark) == ["Event 1 hovered", "Event 1 clicked",
                                  "Event 0 closed"],
                "after a layout update the highlight stays on its entry: %s" % d.since(mark))
        d.dismiss()

        # A click on the window dismisses the menu, and the window gets the
        # keyboard.
        mark = d.open_menu()
        d.click(OUTPUT_W // 2, OUTPUT_H // 2, BTN_LEFT)
        time.sleep(0.4)
        d.check("Event 0 closed" in d.since(mark), "a click on the window closes the menu")
        d.keys_reach_window("d", "after a click on the window, typing reaches it")
    finally:
        d.stop()
    return d.failures


if __name__ == "__main__":
    if sys.argv[1] == "item":
        run_item(sys.argv[2])
    else:
        failures = run_checks(sys.argv[1])
        if failures:
            sys.exit("%d check(s) failed" % len(failures))
