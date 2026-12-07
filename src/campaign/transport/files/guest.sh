set -e

guest_keygen() {
    local key=$1
    install -d -m 0700 -- "${key%/*}"
    ssh-keygen -q -t ed25519 -C cloud-stress -N '' -f "$key" >/dev/null
    cat -- "$key.pub"
}

cloud_init_wait() {
    local code=0
    cloud-init status --wait >/dev/null || code=$?
    echo "$code"
}

cloud_init_detail() {
    cloud-init status --long 2>&1 || true
}

interface_name() {
    local path
    for path in /sys/class/net/*; do
        if [[ $(cat -- "$path/address") == "$1" ]]; then
            basename -- "$path"
        fi
    done
}

interface_mtu() {
    ip link set "$1" up
    cat -- "/sys/class/net/$1/mtu"
}

latest_sample() {
    systemctl is-active --quiet "$1.service"
    date +%s.%N
    tail -n 1 -- "$2"
}

"$@"
