"""Drive the Locate Pointer seat settings and observe the headless output."""

import json
import os
from pathlib import Path
import subprocess
import time


def command(*args):
    return subprocess.check_output(args, timeout=5)


def check_seat(state, key):
    seats = json.loads(command("swaymsg", "-r", "-t", "get_seats"))
    seat = next(seat for seat in seats if seat["name"] == "seat0")
    actual = (seat.get("locate_pointer"), seat.get("locate_pointer_key"))
    if actual != (state, key):
        raise RuntimeError(f"get_seats Locate Pointer: expected {(state, key)}, got {actual}")
    print(f"PASS: get_seats reports Locate Pointer {state} with {key}", flush=True)


def capture():
    # Omit the hardware cursor. The solid background is the only other surface.
    return command("grim", "-o", "HEADLESS-1", "-t", "ppm", "-")


def wait_for(condition, failure, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        frame = capture()
        if condition(frame):
            return frame
    raise RuntimeError(failure)


def expect_no_ripple(baseline, description, *keys):
    command("wtype", *keys)
    # Sample throughout the ripple's documented lifetime. Screencopy waits for
    # frames, so this checks the output continuously without a fixed delay.
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        if capture() != baseline:
            raise RuntimeError(f"unexpected ripple after {description}")
    print(f"PASS: no ripple after {description}", flush=True)


def main():
    check_seat("disabled", "Control_L")
    command("swaymsg", "seat seat0 locate_pointer_key F8")
    command("swaymsg", "seat seat0 locate_pointer enabled")
    check_seat("enabled", "F8")

    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    (socket,) = (path for path in runtime.glob("wayland-*") if path.is_socket())
    os.environ["WAYLAND_DISPLAY"] = socket.name
    command("swaymsg", "seat seat0 cursor set 160 120")
    background = bytes.fromhex("214161") * (320 * 240)
    baseline = wait_for(lambda frame: frame.endswith(background), "background did not appear")

    tap = ("-P", "F8", "-p", "F8")
    command("wtype", *tap)
    wait_for(lambda frame: frame != baseline, "locate key tap did not draw a ripple", seconds=1)
    wait_for(lambda frame: frame == baseline, "ripple did not disappear")
    print("PASS: locate key tap drew a ripple that disappeared", flush=True)

    expect_no_ripple(baseline, "a chord", "-P", "F8", "-P", "F9", "-p", "F9", "-p", "F8")
    command("swaymsg", "seat seat0 locate_pointer disabled")
    check_seat("disabled", "F8")
    expect_no_ripple(baseline, "a tap with Locate Pointer disabled", *tap)


if __name__ == "__main__":
    main()
