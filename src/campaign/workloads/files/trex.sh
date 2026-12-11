set -e

connect_plugs() {
    local name=$1 plug
    shift
    for plug; do
        snap connect "$name:$plug"
    done
}

install_guest() {
    local name=$1 channel=$2 no_watchdog=$3
    shift 3
    snap install "$name" --channel="$channel"
    snap set "$name" no-watchdog="$no_watchdog"
    snap refresh --hold "$name"
    connect_plugs "$name" "$@"
    snap list "$name" | awk 'NR==2 {print $2 " rev " $3}'
}

install_host() {
    local out
    out=$(LC_ALL=C snap install "$1" --channel="$2" 2>&1)
    printf '%s\n' "$out"
    case "$out" in
        *' is already installed'*) return 0 ;;
    esac
    snap set "$1" no-watchdog="$3"
    snap refresh --hold "$1"
}

load_rules() {
    printf '%s' "$1" | nft -f -
}

"$@"
