#!/usr/bin/env bash
# The whole check of CI's Linux job on one box: every test file is a pytest of its own, one
# per core at a time. Arguments: test files (default: all). Prints failures and the slowest files.
set -uo pipefail
out=$(mktemp -d); export out; start=$SECONDS
run() {
    local name began=$EPOCHREALTIME; name=$(basename "$1" .py)
    if uv run --no-sync pytest "$1" >"$out/$name.log" 2>&1; then state=ok; else state=FAILED; fi
    printf '%s %6.1f %s\n' "$state" "$(bc <<<"$EPOCHREALTIME - $began")" "$1" >>"$out/times"
}
export -f run
if [ $# -eq 0 ]; then
    set -- tests/test_*.py
    uv run --no-sync ruff check . || touch "$out/broken"
    uv run --no-sync ruff format --check -q . || touch "$out/broken"
    uv run --no-sync python scripts/code_size.py || touch "$out/broken"
    uv run --no-sync mypy || touch "$out/broken"
fi
ls -S "$@" | xargs -P "${JOBS:-$(nproc)}" -I{} bash -c 'run {}'  # the big files first
grep -h '^FAILED\|^ERROR' "$out"/*.log
[ -e "$out/broken" ] && echo "BROKEN: ruff, format, size gate or mypy (see above)"
echo "slowest:"; sort -k2 -rn "$out/times" | head -8
echo "$(wc -l <"$out/times") files, $(grep -c '^FAILED' "$out/times") failed, $((SECONDS - start)) s; logs in $out"
! [ -e "$out/broken" ] && ! grep -q '^FAILED' "$out/times"
