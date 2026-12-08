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

load_rules() {
    printf '%s' "$1" | nft -f -
}

"$@"
