#!/usr/bin/env bash
set -euo pipefail
umask 077

instance="local:pi-sandbox"
host_uid="$(id -u)"
host_gid="$(id -g)"

if [[ $# -ne 0 ]]; then
    echo "Usage: bash pi/configure-incus-user.sh" >&2
    exit 2
fi

if [[ "$host_uid" == 0 || "$host_gid" == 0 || -n "${SUDO_UID:-}" ]]; then
    echo "Error: run this script as your regular host user, without sudo or group 0." >&2
    exit 1
fi

for command_name in incus python3 flock; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        echo "Error: required command not found: $command_name" >&2
        exit 1
    fi
done

# Share the lifecycle lock with the launcher, including its final stop operation.
lock_dir="${XDG_RUNTIME_DIR:-$HOME/.cache}/pi-incus"
mkdir -p -m 700 "$lock_dir"
exec 9>"$lock_dir/instance.lock"
flock 9

instance_state="$(incus query local:/1.0/instances/pi-sandbox)"
mapping_state="$(printf '%s' "$instance_state" | python3 -c '
import json
import sys

state = json.load(sys.stdin)
uid, gid = sys.argv[1:]

def fail(message):
    print("Error: " + message, file=sys.stderr)
    sys.exit(1)

if state.get("type") != "container":
    fail("local:pi-sandbox must be a container.")
if state.get("status") != "Stopped":
    fail("close all Pi sessions and stop local:pi-sandbox before configuring its mapping.")

config = state["config"]
expanded = state["expanded_config"]
devices = state["expanded_devices"]
if str(expanded.get("security.privileged", "false")).lower() not in ("", "false", "0"):
    fail("local:pi-sandbox must remain unprivileged; inspect its instance and profile configuration.")

stale = sorted(name for name in devices if name.startswith("piw-"))
if stale:
    fail("project mounts remain: " + ", ".join(stale) +
         ". Inspect them and remove orphan mounts before retrying.")
if "workspace" in devices:
    fail("the legacy workspace device is still attached. Inspect it with "
         "incus config show local:pi-sandbox --expanded, then remove that device explicitly.")

for name in ("pi-auth", "pi-append-system-prompt", "pi-settings.json"):
    if name in devices and str(devices[name].get("shift", "false")).lower() != "true":
        fail("credential/configuration device " + name + " must retain shift=true.")

expected = f"uid {uid} 0\ngid {gid} 0"
current = expanded.get("raw.idmap", "").strip()
local = config.get("raw.idmap", "").strip()
if current and current != local:
    fail("raw.idmap is inherited from a profile; review it before configuring this instance.")
if current and current != expected:
    fail("raw.idmap already contains a different mapping; preserve and review it manually.")
print("configured" if current == expected else "new")
' "$host_uid" "$host_gid")"

subuid_file=/etc/subuid
subgid_file=/etc/subgid
have_uidmap=0
have_gidmap=0
command -v newuidmap >/dev/null 2>&1 && have_uidmap=1
command -v newgidmap >/dev/null 2>&1 && have_gidmap=1

# Incus also supports hosts without any shadow UID/GID allocation mechanism.
if [[ -e "$subuid_file" || -e "$subgid_file" || "$have_uidmap" == 1 || "$have_gidmap" == 1 ]]; then
    if [[ ! -r "$subuid_file" || ! -r "$subgid_file" || "$have_uidmap" != 1 || "$have_gidmap" != 1 ]]; then
        echo "Error: incomplete subordinate-ID setup. Both /etc/subuid, /etc/subgid and the newuidmap/newgidmap commands are required." >&2
        exit 1
    fi

    missing=0
    for id_type in uid gid; do
        if [[ "$id_type" == uid ]]; then
            allocation_file="$subuid_file"
            host_id="$host_uid"
        else
            allocation_file="$subgid_file"
            host_id="$host_gid"
        fi

        if ! awk -F: '($1 == "root" || $1 == "0") && $3 >= 65536 { found = 1 } END { exit !found }' "$allocation_file"; then
            echo "Error: $allocation_file needs an existing root allocation of at least 65536 IDs. Repair the Incus base allocation before retrying." >&2
            exit 1
        fi

        if ! awk -F: -v id="$host_id" '($1 == "root" || $1 == "0") && id >= $2 && id < $2 + $3 { found = 1 } END { exit !found }' "$allocation_file"; then
            printf 'Required host permission: sudo usermod --add-sub%ss %s-%s root\n' "$id_type" "$host_id" "$host_id" >&2
            missing=1
        fi
    done

    if (( missing )); then
        echo "Run the listed commands, preserving all existing ranges, then rerun this script." >&2
        exit 1
    fi
fi

if [[ "$mapping_state" == configured ]]; then
    printf '%s already maps container root to host %s:%s.\n' "$instance" "$host_uid" "$host_gid"
    exit 0
fi

backup_root="${XDG_STATE_HOME:-$HOME/.local/state}/pi-incus"
mkdir -p -m 700 "$backup_root"
backup_dir="$(mktemp -d "$backup_root/$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")"
incus config show "$instance" >"$backup_dir/pi-sandbox.yaml"

printf 'Configuration backup: %s\n' "$backup_dir/pi-sandbox.yaml"
mapping="$(printf 'uid %s 0\ngid %s 0' "$host_uid" "$host_gid")"
incus config set "$instance" raw.idmap "$mapping"

printf '%s now maps container root to host %s:%s on its next start.\n' "$instance" "$host_uid" "$host_gid"
echo "Use the updated Pi launcher; workspace devices must use shift=false."
printf 'Rollback with the instance stopped: incus config edit %s < %q\n' "$instance" "$backup_dir/pi-sandbox.yaml"
