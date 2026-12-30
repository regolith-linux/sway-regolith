#!/bin/sh
# In-build check for 45-click-assist: sway -C accepts every click assist and
# mouse keys seat setting, and the deprecated input mouse_keys options, and
# refuses each malformed line. Runs the freshly built binary; needs neither a
# display nor trawld.
set -eu

SWAY=${1:?usage: $0 path/to/built/sway}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -m 700 "$tmp/run"
export XDG_RUNTIME_DIR="$tmp/run"
export WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman
export DBUS_SESSION_BUS_ADDRESS="unix:path=$tmp/no-bus"

fail() {
	cat "$tmp/out.log"
	echo "FAIL: $*"
	exit 1
}

cat > "$tmp/valid" <<'EOF'
seat * secondary_click enabled
seat seat0 secondary_click_delay 1
seat * hover_click disabled
seat * hover_click_delay 2147483647
seat * hover_click_threshold 0
seat * hover_click_mode gesture
seat * hover_click_type none
seat * hover_click_gesture single none
seat * hover_click_gesture double left
seat * hover_click_gesture drag right
seat * hover_click_gesture secondary down
seat * mouse_keys enabled
seat * mouse_keys_init_delay 0
seat * mouse_keys_accel_time 1
seat * mouse_keys_max_speed 2000
input type:keyboard mouse_keys enabled
input type:keyboard mouse_keys_init_delay 0
input type:keyboard mouse_keys_accel_time 0
input type:keyboard mouse_keys_max_speed 1
EOF
if ! "$SWAY" -C -c "$tmp/valid" > "$tmp/out.log" 2>&1; then
	fail "valid settings rejected"
fi

count=0
while IFS= read -r line; do
	printf '%s\n' "$line" > "$tmp/invalid"
	if "$SWAY" -C -c "$tmp/invalid" > "$tmp/out.log" 2>&1; then
		fail "accepted: $line"
	fi
	count=$((count + 1))
done <<'EOF'
seat * secondary_click on
seat * secondary_click
seat * secondary_click_delay 0
seat * secondary_click_delay -1
seat * hover_click yes
seat * hover_click_delay 2147483648
seat * hover_click_delay 1.5
seat * hover_click_delay 10 20
seat * hover_click_threshold -1
seat * hover_click_threshold 0x10
seat * hover_click_mode dwell
seat * hover_click_type triple
seat * hover_click_gesture single
seat * hover_click_gesture single sideways
seat * hover_click_gesture middle left
seat * mouse_keys on
seat * mouse_keys_init_delay -1
seat * mouse_keys_accel_time 0
seat * mouse_keys_max_speed 0
seat * mouse_keys_max_speed fast
input type:keyboard mouse_keys on
input type:keyboard mouse_keys_init_delay -1
input type:keyboard mouse_keys_accel_time -1
input type:keyboard mouse_keys_max_speed 0
EOF

echo "PASS: click-assist-config ($count malformed lines refused)"
