#!/usr/bin/python3
"""Checks of the xembed-tray autopkgtest (51-xembed-tray).

Starts headless sway with Xwayland and a bar with a tray on the private
session bus this test runs in, docks XEmbed tray icons from this process
(python3-xlib) and reads the StatusNotifierItems that sway-xembed-tray
publishes for them (python3-gi). Also checks that the bar's watcher keeps
an item whose bus name merely starts with the name of one that went away.

  xembed-tray.py <work directory>
"""
import os
import re
import signal
import subprocess
import sys
import time

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402
from Xlib import X, display  # noqa: E402
from Xlib import error as xerror  # noqa: E402
from Xlib.protocol import event  # noqa: E402

SWAY = os.environ.get("SWAY", "/usr/bin/sway")
DEADLINE = 10.0
WATCHER = "org.kde.StatusNotifierWatcher"
ITEM = "org.kde.StatusNotifierItem"
CONFIG = """output HEADLESS-1 mode 1280x800 position 0 0
xwayland force
font pango:DejaVu Sans Mono 10
exec_always echo "$DISPLAY" > {work}/display.tmp && mv {work}/display.tmp \
{work}/display
bar {{
    status_command true
    position top
    height 30
    tray_output *
}}
"""

work = sys.argv[1]
failures = []


def check(cond, what, detail=""):
    print(("ok   " if cond else "FAIL ") + what +
          (": " + str(detail) if detail and not cond else ""), flush=True)
    if not cond:
        failures.append(what)


def wait_for(pred, deadline=DEADLINE):
    end = time.monotonic() + deadline
    while True:
        value = pred()
        if value or time.monotonic() > end:
            return value
        time.sleep(0.05)


bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)


def call(dest, path, iface, method, sig=None, args=None, conn=None):
    params = GLib.Variant(sig, args) if sig else None
    reply = (conn or bus).call_sync(dest, path, iface, method, params, None,
                                    Gio.DBusCallFlags.NO_AUTO_START, 5000,
                                    None)
    return reply.unpack()


def items():
    try:
        return list(call(WATCHER, "/StatusNotifierWatcher",
                         "org.freedesktop.DBus.Properties", "Get", "(ss)",
                         (WATCHER, "RegisteredStatusNotifierItems"))[0])
    except GLib.Error:
        return []


def props(item):
    return call(item.split("/")[0], "/StatusNotifierItem",
                "org.freedesktop.DBus.Properties", "GetAll", "(s)",
                (ITEM,))[0]


def item_call(item, method, sig, args):
    call(item.split("/")[0], "/StatusNotifierItem", ITEM, method, sig, args)


def helper_pids():
    pids = []
    for entry in os.listdir("/proc"):
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                argv0 = f.read().split(b"\0")[0]
            if os.path.basename(argv0) == b"sway-xembed-tray":
                pids.append(int(entry))
        except (OSError, ValueError):
            pass
    return pids


class Icon:
    """A System Tray 0.3 client with a depth-24 icon: red left half, green
    top right, blue bottom right."""

    def __init__(self, dpy, klass, flags=1):
        self.dpy = dpy
        root = dpy.screen().root
        self.win = root.create_window(
            0, 0, 1, 1, 0, dpy.screen().root_depth, X.InputOutput,
            X.CopyFromParent, background_pixel=0,
            event_mask=X.StructureNotifyMask | X.ButtonPressMask |
            X.ButtonReleaseMask | X.ExposureMask)
        self.win.set_wm_class(klass.lower(), klass)
        self.win.set_wm_name(klass + " icon")
        self.info = dpy.intern_atom("_XEMBED_INFO")
        self.win.change_property(self.info, self.info, 32, [0, flags])
        self.gc = self.win.create_gc()
        self.events = []
        sel = dpy.intern_atom("_NET_SYSTEM_TRAY_S0")
        owner = dpy.get_selection_owner(sel)
        opcode = dpy.intern_atom("_NET_SYSTEM_TRAY_OPCODE")
        owner.send_event(event.ClientMessage(
            window=owner, client_type=opcode,
            data=(32, [X.CurrentTime, 0, self.win.id, 0, 0])))
        dpy.flush()

    def paint(self):
        for colour, rect in ((0xff0000, (0, 0, 11, 22)),
                             (0x00ff00, (11, 0, 11, 11)),
                             (0x0000ff, (11, 11, 11, 11))):
            self.gc.change(foreground=colour)
            self.win.fill_rectangle(self.gc, *rect)
        self.dpy.flush()

    def pump(self):
        while self.dpy.pending_events():
            ev = self.dpy.next_event()
            if ev.type in (X.MapNotify, X.Expose) and ev.window == self.win:
                self.paint()
            self.events.append(ev)
        return self.events

    def press_after(self, mark):
        for ev in self.pump()[mark:]:
            if ev.type == X.ButtonPress:
                return ev
        return None


def expected_pixels():
    out = bytearray()
    for y in range(22):
        for x in range(22):
            out += bytes((0xff, 0xff, 0, 0) if x < 11 else
                         (0xff, 0, 0xff, 0) if y < 11 else (0xff, 0, 0, 0xff))
    return bytes(out)


def item_for(icon):
    for item in items():
        try:
            if props(item)["WindowId"] == icon.win.id:
                return item
        except GLib.Error:
            pass
    return None


def private_connection(name):
    address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
    conn = Gio.DBusConnection.new_for_address_sync(
        address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
        Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
    call("org.freedesktop.DBus", "/org/freedesktop/DBus",
         "org.freedesktop.DBus", "RequestName", "(su)", (name, 4), conn=conn)
    call(WATCHER, "/StatusNotifierWatcher", WATCHER,
         "RegisterStatusNotifierItem", "(s)", (name,), conn=conn)
    return conn


def check_watcher_prefix():
    one = private_connection("org.example.Item-1")
    ten = private_connection("org.example.Item-10")
    ids = ["org.example.Item-1/StatusNotifierItem",
           "org.example.Item-10/StatusNotifierItem"]
    check(wait_for(lambda: all(i in items() for i in ids)),
          "the watcher registers two items", items())
    one.close_sync(None)
    check(wait_for(lambda: ids[0] not in items()),
          "an item goes away with its bus name", items())
    time.sleep(1)
    check(ids[1] in items(),
          "an item whose bus name only starts with that name stays",
          items())
    ten.close_sync(None)
    wait_for(lambda: ids[1] not in items())


def title_of(item):
    try:
        return props(item)["Title"]
    except GLib.Error:
        return None


def check_hostile_clients(dpy, root, b, item_b):
    """What another X client can send must not break the helper or other
    programs' icons."""
    # Forged structure events about b, sent to its container
    container = b.win.query_tree().parent
    for ev in (event.DestroyNotify(event=container, window=b.win),
               event.ReparentNotify(event=container, window=b.win,
                                    parent=root, x=0, y=0, override=0)):
        container.send_event(ev, event_mask=X.SubstructureNotifyMask)
    dpy.flush()
    time.sleep(1)
    try:
        parent = b.win.query_tree().parent
    except xerror.XError:
        parent = None
    check(parent == container and items() == [item_b],
          "forged DestroyNotify and ReparentNotify leave the icon docked",
          (parent, items()))

    # A malformed _XEMBED_INFO and a long title with noncharacters
    g = Icon(dpy, "Gamma")
    item_g = wait_for(lambda: (g.pump(), item_for(g))[1])
    g.win.change_property(g.info, g.info, 8, b"\1\2\3")
    g.win.change_property(dpy.intern_atom("_NET_WM_NAME"),
                          dpy.intern_atom("UTF8_STRING"), 8,
                          b"Gamma \xef\xbf\xbf" + b"x" * 100000)
    dpy.flush()
    prefix = "Gamma \u00ef\u00bf\u00bf"
    title = wait_for(lambda: (g.pump(), item_g and
                              (title_of(item_g) or "").startswith(prefix) and
                              title_of(item_g))[1])
    check(title and len(title) <= 16384 and item_for(g) == item_g,
          "an icon with a malformed _XEMBED_INFO and a long title with "
          "noncharacters stays published with a readable title",
          (item_g, title and title[:20], title and len(title)))

    # Many icons: the helper docks at most 64
    pids = helper_pids()
    flood = [Icon(dpy, "Flood%d" % i) for i in range(70)]
    wait_for(lambda: len(items()) >= 64)
    time.sleep(1)
    check(len(items()) == 64 and helper_pids() == pids,
          "at most 64 icons are docked", (len(items()), pids, helper_pids()))
    for icon in flood + [g]:
        icon.win.destroy()
    dpy.flush()
    check(wait_for(lambda: items() == [item_b], 30),
          "their items go away with them", items())


def main():
    conf = os.path.join(work, "config")
    with open(conf, "w") as f:
        f.write(CONFIG.format(work=work))
    log = open(os.path.join(work, "sway.log"), "w")
    sway = subprocess.Popen([SWAY, "-c", conf], stdout=log,
                            stderr=subprocess.STDOUT)
    try:
        path = os.path.join(work, "display")
        check(wait_for(lambda: os.path.exists(path)),
              "sway starts with Xwayland")
        dpy = display.Display(open(path).read().strip())
        root = dpy.screen().root
        check(wait_for(lambda: WATCHER in call(
                  "org.freedesktop.DBus", "/org/freedesktop/DBus",
                  "org.freedesktop.DBus", "ListNames")[0]),
              "swaybar provides the watcher")

        check_watcher_prefix()

        sel = dpy.intern_atom("_NET_SYSTEM_TRAY_S0")
        owned = wait_for(lambda: dpy.get_selection_owner(sel) != X.NONE)
        check(owned, "sway-xembed-tray owns the tray selection")
        if not owned:
            return

        a = Icon(dpy, "Alpha")
        item = wait_for(lambda: (a.pump(), item_for(a))[1])
        check(item is not None, "a docked icon is published as an item",
              items())
        if item:
            p = props(item)
            check(p.get("Id") == "Alpha" and p.get("Title") == "Alpha icon" and
                  p.get("Category") == "ApplicationStatus" and
                  p.get("ItemIsMenu") is False and "Menu" not in p,
                  "item properties", p)
            check(re.fullmatch(r"org\.kde\.StatusNotifierItem-[0-9]+-[0-9]+"
                               r"/StatusNotifierItem", item) is not None,
                  "the item is registered under its own well-known bus name",
                  item)
            geom = a.win.get_geometry()
            check((geom.width, geom.height) == (22, 22), "icon kept at 22x22",
                  (geom.width, geom.height))
            pixels = wait_for(lambda: (a.pump(),
                                       bytes(props(item)["IconPixmap"][0][2])
                                       == expected_pixels())[1])
            check(pixels, "IconPixmap holds the icon's pixels")

            for method, button in (("Activate", 1), ("ContextMenu", 3)):
                mark = len(a.pump())
                item_call(item, method, "(ii)", (300, 200))
                press = wait_for(lambda: a.press_after(mark))
                check(press is not None and press.detail == button and
                      (press.root_x, press.root_y) == (300, 200) and
                      (press.event_x, press.event_y) == (11, 11),
                      "%s clicks the icon with button %d" % (method, button),
                      press and (press.detail, press.root_x, press.root_y))

        b = Icon(dpy, "Beta", flags=0)
        time.sleep(1)
        b.pump()
        check(item_for(b) is None,
              "an icon without XEMBED_MAPPED is not published")
        b.win.change_property(b.info, b.info, 32, [0, 1])
        dpy.flush()
        item_b = wait_for(lambda: (b.pump(), item_for(b))[1])
        check(item_b is not None and items() == [item, item_b],
              "setting XEMBED_MAPPED publishes it after the first", items())

        a.win.destroy()
        dpy.flush()
        check(wait_for(lambda: items() == [item_b]),
              "a destroyed icon's item goes away", items())

        check_hostile_clients(dpy, root, b, item_b)

        # A helper that dies without handing its icons back leaves them on
        # the root window, unmapped, rather than destroying them.
        pids = helper_pids()
        check(len(pids) == 1, "one helper runs", pids)
        for pid in pids:
            os.kill(pid, signal.SIGKILL)

        def icon_state():
            try:
                return (b.win.query_tree().parent,
                        b.win.get_attributes().map_state)
            except xerror.XError:
                return None  # destroyed

        end = time.monotonic() + DEADLINE
        state = icon_state()
        while (state is not None and state[0] != root and
               time.monotonic() < end):
            time.sleep(0.05)
            state = icon_state()
        check(state is not None,
              "a killed helper leaves the icon window alive")
        check(state is not None and state[0] == root and
              state[1] == X.IsUnmapped,
              "it leaves the icon on the root window, unmapped", state)
        check(wait_for(lambda: items() == []),
              "the killed helper's items go away", items())
    finally:
        sway.terminate()
        try:
            sway.wait(10)
        except subprocess.TimeoutExpired:
            sway.kill()


main()
if failures:
    print(open(os.path.join(work, "sway.log")).read()[-3000:])
    sys.exit(1)
