"""Check RUN_COMMAND_WITH_ID and the request_id of input events (60-ipc-request-id).

Usage: ipc-request-id.py protocol|events. Talks to the sway at SWAYSOCK.
"""

import json
import os
import socket
import struct
import sys
import time

MAGIC = b"i3-ipc"
RUN_COMMAND = 0
GET_WORKSPACES = 1
SUBSCRIBE = 2
GET_VERSION = 7
SEND_TICK = 10
GET_INPUTS = 100
RUN_COMMAND_WITH_ID = 200
EVENT = 1 << 31
WORKSPACE_EVENT = EVENT | 0
TICK_EVENT = EVENT | 7
INPUT_EVENT = EVENT | 21


class Client:
    def __init__(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(os.environ["SWAYSOCK"])

    def send(self, kind, payload):
        if not isinstance(payload, bytes):
            payload = payload.encode()
        self.sock.sendall(MAGIC + struct.pack("=II", len(payload), kind) + payload)

    def _read(self, size):
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise RuntimeError("sway closed the connection")
            data += chunk
        return data

    def receive(self):
        header = self._read(14)
        if header[:6] != MAGIC:
            raise RuntimeError(f"bad magic {header[:6]!r}")
        size, kind = struct.unpack("=II", header[6:])
        return kind, json.loads(self._read(size))

    def request(self, kind, payload=""):
        self.send(kind, payload)
        reply_kind, reply = self.receive()
        if reply_kind != kind:
            raise RuntimeError(f"reply of type {reply_kind} to a message of type {kind}")
        return reply

    def command(self, command):
        return self.request(RUN_COMMAND, command)

    def command_with_id(self, request_id, command):
        payload = json.dumps({"request_id": request_id, "command": command})
        return self.request(RUN_COMMAND_WITH_ID, payload)


class Subscriber(Client):
    def __init__(self, events):
        super().__init__()
        if not self.request(SUBSCRIBE, json.dumps(events))["success"]:
            raise RuntimeError(f"subscribing to {events} failed")
        self.ticks = 0
        # The first tick, sent to every new subscriber, is no fence.
        if "tick" in events:
            kind, event = self.receive()
            if kind != TICK_EVENT or not event["first"]:
                raise RuntimeError(f"expected the first tick, got {kind:#x} {event}")

    def until_fence(self, sender):
        """The events sway sends before a tick that `sender` sends now."""
        self.ticks += 1
        payload = f"fence-{self.ticks}"
        if not sender.request(SEND_TICK, payload)["success"]:
            raise RuntimeError("send_tick failed")
        events = []
        while True:
            kind, event = self.receive()
            if kind == TICK_EVENT and event["payload"] == payload:
                return events
            events.append((kind, event))


def check(condition, description):
    if not condition:
        raise RuntimeError(description)
    print(f"PASS: {description}", flush=True)


def workspace_names(client):
    return sorted(ws["name"] for ws in client.request(GET_WORKSPACES))


def protocol():
    client = Client()
    version = client.request(GET_VERSION)
    check("request_id" in version.get("extensions", []),
          f"get_version lists the request_id extension ({version.get('extensions')})")

    plain = client.command("workspace 2")
    tagged = client.command_with_id("test-1", "workspace 3")
    check(plain == tagged == [{"success": True}],
          f"RUN_COMMAND_WITH_ID replies like RUN_COMMAND ({plain}, {tagged})")
    check("3" in workspace_names(client), "RUN_COMMAND_WITH_ID runs its command")

    plain = client.command("workspace 4\nworkspace 5; nonsense")
    tagged = client.command_with_id("test-2", "workspace 4\nworkspace 5; nonsense")
    check(plain == tagged and len(plain) == 3 and plain[2]["success"] is False,
          "a command list with newlines and a failing command replies the same both ways")

    before = workspace_names(client)
    bad = [
        "not json",
        "[]",
        json.dumps({"command": "workspace 9"}),
        json.dumps({"request_id": "", "command": "workspace 9"}),
        json.dumps({"request_id": 7, "command": "workspace 9"}),
        json.dumps({"request_id": "test-3"}),
        json.dumps({"request_id": "test-3", "command": ["workspace 9"]}),
    ]
    for payload in bad:
        reply = client.request(RUN_COMMAND_WITH_ID, payload)
        check(len(reply) == 1 and reply[0]["success"] is False
              and reply[0]["parse_error"] is True,
              f"payload {payload} is refused as a parse error")
    check(workspace_names(client) == before, "a refused payload runs nothing")

    # The connection still works after the refusals, for both message types.
    check(client.command_with_id("test-4", "workspace 1") == [{"success": True}]
          and client.command("workspace 1") == [{"success": True}],
          "the connection keeps working after a refused payload")


def keyboard(client):
    inputs = client.request(GET_INPUTS)
    keyboards = [i for i in inputs if i["type"] == "keyboard"]
    if len(keyboards) != 1:
        raise RuntimeError(f"expected one keyboard, got {inputs}")
    return keyboards[0]


def input_events(events):
    return [event for kind, event in events if kind == INPUT_EVENT]


def events():
    inputd = Client()
    user = Client()
    events = Subscriber(["input", "workspace", "tick"])
    check(keyboard(user)["xkb_active_layout_name"] == "English (US)",
          "the X11 keyboard starts with the configured layout")

    user.command_with_id("inputd-1", "input type:keyboard xkb_layout de")
    seen = input_events(events.until_fence(user))
    check(len(seen) >= 1 and all(e["request_id"] == "inputd-1" for e in seen)
          and seen[-1]["change"] == "xkb_keymap",
          f"a tagged command's input events carry its id ({[e.get('request_id') for e in seen]})")
    check(seen[-1]["input"]["xkb_active_layout_name"] == "German",
          "the tagged event describes the device after the change")

    user.command("input type:keyboard xkb_layout fr")
    seen = input_events(events.until_fence(user))
    check(len(seen) >= 1 and all(set(e) == {"change", "input"} for e in seen),
          "an untagged command's events are as before: no request_id")

    # Each client's commands are marked with that client's id only, whatever
    # the order they reach sway in.
    for round in range(5):
        inputd.command_with_id(f"inputd-r{round}", "input type:keyboard xkb_layout de")
        user.command("input type:keyboard xkb_layout us")
        inputd.command_with_id(f"inputd-s{round}", "input type:keyboard xkb_layout fr")
        seen = input_events(events.until_fence(user))
        ids = [e.get("request_id") for e in seen]
        check(ids == [f"inputd-r{round}", None, f"inputd-s{round}"],
              f"interleaved tagged and untagged commands, round {round}: {ids}")

    inputd.command_with_id("inputd-list", "input type:keyboard xkb_layout de; "
                           "input type:keyboard xkb_layout us")
    seen = input_events(events.until_fence(user))
    check([e.get("request_id") for e in seen] == ["inputd-list", "inputd-list"],
          "every event of a tagged command list carries the id")

    # A reload resets the keyboard from an idle callback, after the reply: its
    # events carry no id, even when a tagged command asked for the reload,
    # and sway sends them before its workspace reload event, all before a
    # tick that a client sends once it has seen the first of them.
    inputd.command_with_id("inputd-de", "input type:keyboard xkb_layout de")
    events.until_fence(user)
    reply = inputd.command_with_id("inputd-reload", "reload")
    check(reply == [{"success": True}], "a tagged reload succeeds")
    kind, first = events.receive()
    check(kind == INPUT_EVENT and "request_id" not in first,
          f"the reload's first input event carries no id ({kind:#x} {first})")
    rest = events.until_fence(user)
    kinds = [(kind, event.get("change")) for kind, event in rest]
    check((WORKSPACE_EVENT, "reload") in kinds,
          f"the reload's workspace event comes before a tick sent after its first reset ({kinds})")
    after_reload = kinds[kinds.index((WORKSPACE_EVENT, "reload")):]
    check(all(kind != INPUT_EVENT for kind, _ in after_reload),
          "no input event of the reload follows its workspace event")
    check(all("request_id" not in e for e in input_events(rest)),
          "none of the reload's input events carries an id")
    check(keyboard(user)["xkb_active_layout_name"] == "English (US)",
          "the reload put the configured layout back")


def main():
    if sys.argv[1:] == ["protocol"]:
        protocol()
    elif sys.argv[1:] == ["events"]:
        events()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: {e}", flush=True)
        sys.exit(1)
