# Pi sandbox via Docker (Bash and Zsh).
pi-sandbox-docker() {
    docker run --rm -it \
        -v "${PWD}:/workspace" \
        -v "pi-agent-home:/root/.pi/agent" \
        pi-sandbox "$@"
}

# The Incus helper requires Zsh's local traps and dynamic scoping.
if [ -n "${ZSH_VERSION:-}" ]; then
pi-sandbox-incus-shared() (
    emulate -L zsh
    setopt localtraps

    local instance="local:pi-sandbox"
    local host_uid host_gid host_mapping
    local source_dir project_name safe_name hash device target
    local lock_dir="${XDG_RUNTIME_DIR:-$HOME/.cache}/pi-incus"
    local lock_fd
    local exit_code=0
    local cleanup_code=0
    local mounted=0
    local cleaning=0

    host_uid="$(id -u)" || return 1
    host_gid="$(id -g)" || return 1
    if (( host_uid == 0 || host_gid == 0 )) || [[ -n "${SUDO_UID:-}" ]]; then
        echo "Error: run pi as your regular host user, without sudo." >&2
        return 1
    fi

    if ! command -v flock >/dev/null 2>&1; then
        echo "Error: flock is required (install util-linux)." >&2
        return 1
    fi

    mkdir -p -m 700 "$lock_dir" || return 1
    exec {lock_fd}>"$lock_dir/instance.lock" || return 1

    _pi_sandbox_shared_cleanup() {
        (( mounted )) || return 0
        (( cleaning )) && return 0
        cleaning=1

        # Serialize device removal and the last-session stop with new launches.
        flock "$lock_fd" || return 1
        if ! incus config device remove "$instance" "$device"; then
            echo "Error: workspace remains mounted: $device" >&2
            return 1
        fi
        mounted=0

        local devices active_sessions
        devices="$(incus config device list "$instance")" || return 1
        active_sessions="$(printf '%s\n' "$devices" | grep -c '^piw-' || true)"

        if (( active_sessions == 0 )); then
            if incus info "$instance" 2>/dev/null |
                grep -q '^Status: RUNNING$'; then
                incus stop "$instance" || return 1
            fi
            printf '%s \033[31mstopped\033[0m\n' "$instance"
        elif (( active_sessions == 1 )); then
            printf '1 active session, %s \033[33mstill running\033[0m\n' "$instance"
        else
            printf '%s active sessions, %s \033[33mstill running\033[0m\n' \
                "$active_sessions" "$instance"
        fi
    }

    # The subshell keeps traps and the lock descriptor out of the caller's shell.
    trap '
        exit_code=$?
        _pi_sandbox_shared_cleanup
        cleanup_code=$?
        (( exit_code == 0 )) && exit_code=$cleanup_code
        exit "$exit_code"
    ' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP

    flock "$lock_fd" || return 1

    if [[ "$1" == "force-remove" ]]; then
        if [[ $# -ne 2 || -z "$2" ]]; then
            echo "Usage: pi force-remove <project-id>" >&2
            return 2
        fi
        incus config device remove "$instance" "piw-$2"
        return $?
    fi

    source_dir="$(realpath -- "$PWD")" || return 1
    project_name="$(basename -- "$source_dir")"
    safe_name="$(printf '%s' "$project_name" | sed 's/[^[:alnum:]_.-]/-/g')"
    hash="$(printf '%s' "$source_dir" | sha256sum | cut -c1-5)"
    device="piw-${safe_name}-${hash}"
    target="/ws/${safe_name}-${hash}"

    # A running instance may still contain a genuinely active project.
    if incus config device list "$instance" 2>/dev/null |
        grep -Fxq "$device"; then
        if incus info "$instance" 2>/dev/null |
            grep -q '^Status: RUNNING$'; then
            echo "Error: project is already mounted: $target" >&2
            echo "For an orphan session use: pi force-remove ${device#piw-}" >&2
            return 1
        fi
        incus config device remove "$instance" "$device" || return 1
    fi

    if ! incus info "$instance" 2>/dev/null |
        grep -q '^Status: RUNNING$'; then
        incus start "$instance" || return 1
    fi

    # Inspect the running namespace: raw.idmap may still await a restart.
    host_mapping="$(incus exec "$instance" -- sh -c '
        for map in uid gid; do
            while read -r inside outside count; do
                if [ "$inside" = 0 ] && [ "$count" = 1 ]; then
                    printf "%s %s\n" "$map" "$outside"
                fi
            done < "/proc/self/${map}_map"
        done
    ')" || return 1
    if [[ "$host_mapping" != "$(printf 'uid %s\ngid %s' "$host_uid" "$host_gid")" ]]; then
        echo "Error: container root is not mapped to your current host UID/GID." >&2
        echo "Close all sessions, stop pi-sandbox, and run pi/configure-incus-user.sh." >&2
        return 1
    fi

    incus config device add "$instance" "$device" disk \
        source="$source_dir" \
        path="$target" \
        shift=false || return 1
    mounted=1

    # Interactive sessions run concurrently; only lifecycle changes are locked.
    flock -u "$lock_fd" || return 1

    if [[ "$1" == "shell" ]]; then
        shift
        incus exec "$instance" --cwd "$target" -- bash "$@"

    elif [[ "$1" == "list" ]]; then
        shift

        incus exec "$instance" --cwd /workspace -- bash -c '
            package=""
            listing="$(pi list "$@")" || exit $?

            while IFS= read -r line; do
                trimmed="${line#"${line%%[![:space:]]*}"}"

                [[ -z "$trimmed" ]] && continue

                if [[ "$trimmed" == "User packages:" ]]; then
                    printf "%s\n" "$trimmed"
                    continue
                fi

                if [[ "$trimmed" == /* ]]; then
                    path="$trimmed"
                    version=""

                    if [[ -f "$path/package.json" ]]; then
                        version="$(node -p "require(process.argv[1]).version || \"\"" "$path/package.json" 2>/dev/null)"
                    fi

                    if [[ -n "$package" ]]; then
                        if [[ -n "$version" ]]; then
                            printf "  %s - %s\n" "$package" "$version"
                        else
                            printf "  %s\n" "$package"
                        fi
                    fi

                    printf "\033[90m    %s\033[0m\n" "$path"
                    package=""
                else
                    package="$trimmed"
                fi
            done <<< "$listing"

            if [[ -n "$package" ]]; then
                printf "  %s\n" "$package"
            fi
        ' _ "$@"

    else
        incus exec "$instance" --cwd "$target" -- pi "$@"
    fi

    exit_code=$?
    return "$exit_code"
)
alias pi='pi-sandbox-incus-shared'
fi
