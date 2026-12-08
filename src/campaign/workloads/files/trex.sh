set -e

connect_plugs() {
    local name=$1 plug
    shift
    for plug; do
        snap connect "$name:$plug"
    done
}

install_guest() {
    local name=$1 channel=$2
    shift 2
    snap install "$name" --channel="$channel"
    snap refresh --hold "$name"
    connect_plugs "$name" "$@"
    snap list "$name" | awk 'NR==2 {print $2 " rev " $3}'
}

install_host() {
    LC_ALL=C snap install "$1" --channel="$2" 2>&1
}

enable_guest_cores() {
    local dir=$1
    install -d -m 0700 -- "$dir"
    printf '%s\n' "$dir/core.%e.%p.%t" > /proc/sys/kernel/core_pattern
}

check_guest_cores() {
    local dir=$1 config=$2 pid limit
    if [[ $(< /proc/sys/kernel/core_pattern) != "$dir/core.%e.%p.%t" ]]; then
        echo "unexpected guest core dump path" >&2
        return 1
    fi
    for pid in $(pgrep -x _t-rex-64); do
        if ! grep -zFxq -- "$config" "/proc/$pid/cmdline"; then
            continue
        fi
        limit=$(awk '/^Max core file size / {print $5}' "/proc/$pid/limits")
        if [[ $limit == unlimited ]]; then
            return 0
        fi
        echo "TRex PID $pid has an unexpected core limit: ${limit:-unknown}" >&2
        return 1
    done
    echo "could not find the TRex process for $config" >&2
    return 1
}

load_rules() {
    printf '%s' "$1" | nft -f -
}

"$@"
