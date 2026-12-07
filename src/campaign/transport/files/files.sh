set -eo pipefail

write_file() {
    local path=$1
    mkdir -p -- "${path%/*}"
    printf '%s' "$2" > "$path"
}

push_file() {
    local path=$1
    install -d -m 0700 -- "${path%/*}"
    printf '%s' "$2" | base64 -d | gunzip > "$path"
}

fetch_file() {
    local path=$1 limit=$2 size
    cd -- "${path%/*}"
    test -e "$path" || return 0
    size=$(stat -c %s -- "$path")
    if (( size > limit )); then
        echo "evidence too large" >&2
        return 1
    fi
    gzip -c -- "$path" | base64 -w0
}

archive_dir() {
    tar -C "$1" -czf - . | base64 -w0
}

optional_file() {
    cat -- "$1" 2>/dev/null || true
}

own_dir() {
    local path=$1 run_id=$2
    mkdir -p -- "${path%/*}"
    if mkdir -m 0700 -- "$path" 2>/dev/null; then
        printf '%s\n' "$run_id" > "$path/.owner"
    elif ! test -d "$path"; then
        return 1
    elif test "$(cat -- "$path/.owner" 2>/dev/null)" != "$run_id"; then
        echo occupied
    fi
}

remove_dir() {
    local path=$1 run_id=$2
    test ! -e "$path" || {
        test "$(cat -- "$path/.owner")" = "$run_id" && rm -rf -- "$path"
    }
}

"$@"
