#!/bin/bash
set -eu

action=$1
out=$2
content=$3

mkdir -p -- "$out"
case "$action" in
    prefill)
        printf '%s' "$content" > "$out/prefill.fio"
        exec fio "$out/prefill.fio" --output-format=json --output="$out/prefill.json"
        ;;
    run)
        printf '%s' "$content" > "$out/run.py"
        exec python3 "$out/run.py" "$4"
        ;;
    *)
        exit 2
        ;;
esac
