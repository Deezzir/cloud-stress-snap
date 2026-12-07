run_unit() {
    local duration=$1 command=$3
    rc_path=$2
    if [[ -n "$rc_path" ]]; then
        # Bash defers TERM until the foreground timeout stops its child.
        trap 'echo $? > "$rc_path"' EXIT
        trap 'exit 143' TERM
        timeout --kill-after=10 "$duration" bash -c "$command"
    else
        exec timeout --kill-after=10 "$duration" bash -c "$command"
    fi
}

stop_unit() {
    local unit=$1 units active pattern
    shift
    units=$(systemctl list-units --all --plain --no-legend "$unit.service") || return 1
    if [[ -n "$units" ]]; then
        systemctl stop "$unit.service" || return 1
        active=$(systemctl list-units --state=active,activating,reloading,deactivating \
            --plain --no-legend "$unit.service") || return 1
        test -z "$active" || return 1
    fi
    for pattern; do
        reap "$pattern" || return 1
    done
}

reap() {
    local pattern=$1
    pkill -f -- "$pattern" || true
    for _ in 1 2 3 4 5; do
        pgrep -f -- "$pattern" >/dev/null || return 0
        sleep 1
    done
    pkill -KILL -f -- "$pattern" || true
    sleep 1
    ! pgrep -f -- "$pattern" >/dev/null
}

unit_status() {
    systemctl is-active "$1.service" || true
}

in_output_dir() {
    local path=$1 command=$2
    mkdir -p -- "$path" && exec bash -c "$command"
}

append_log() {
    local path=$1
    shift
    exec "$@" >> "$path" 2>&1
}

"$@"
