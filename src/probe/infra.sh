#!/bin/bash

run() {
    local source=$1
    shift
    printf '@@cloud-stress %s\n' "$source"
    "$@" 2>/dev/null
    printf '@@cloud-stress rc %s\n' "$?"
}

nic_speed() {
    grep -Hs . /sys/class/net/*/speed || true
}

run cpu env LC_ALL=C lscpu -J
run kernel uname -r
run memory cat /proc/meminfo
run network ip -j -d link
run nic-speed nic_speed
run storage lsblk -J -b -o NAME,TYPE,SIZE,MODEL,TRAN
run pci lspci -Dn
