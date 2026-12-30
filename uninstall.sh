#!/bin/sh
# KaroX uninstaller for macOS and Linux. In the chat or a terminal: `karox uninstall`;
# without a working KaroX, one line:
#
#     curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.sh | sh
#
# Removes the KaroX program (the uv tool and older venv installs with their launchers) and
# its data folder (settings, saved API keys, sessions, logs: ~/.karox6 or KAROX_HOME). It
# lists everything first and asks once. KAROX_UNINSTALL_YES=1 skips the question;
# KAROX_KEEP_DATA=1 keeps the data folder.
set -u

if [ -t 1 ]; then
    DIM=$(printf '\033[2m'); GREEN=$(printf '\033[32m'); YELLOW=$(printf '\033[33m')
    CYAN=$(printf '\033[36m'); BRAND=$(printf '\033[35m'); BOLD=$(printf '\033[1m'); OFF=$(printf '\033[0m')
else
    DIM=""; GREEN=""; YELLOW=""; CYAN=""; BRAND=""; BOLD=""; OFF=""
fi
done_() { printf '  %s+ %s%s\n' "$GREEN" "$1" "$OFF"; }
warn() { printf '  %s! %s%s\n' "$YELLOW" "$1" "$OFF"; }

printf '\n  %sKaroX%s  %suninstaller%s\n\n' "$BRAND$BOLD" "$OFF" "$DIM" "$OFF"

# The lists below hold one path per line (a path may hold spaces); nothing is a pattern.
NL="
"
set -f
unset CDPATH  # with it, cd may go to another folder than the one named

LOCAL_BIN="$HOME/.local/bin"
UV=$(command -v uv 2>/dev/null || { [ -x "$LOCAL_BIN/uv" ] && echo "$LOCAL_BIN/uv"; } || true)
if [ -n "$UV" ]; then BIN=$("$UV" tool dir --bin 2>/dev/null || true); [ -n "$BIN" ] && LOCAL_BIN="$BIN"; fi
UV_TOOL=0
if [ -n "$UV" ] && "$UV" tool list 2>/dev/null | grep -q '^karox6 '; then UV_TOOL=1; fi

PLAN=""
add() { PLAN="$PLAN
    - $1"; }
[ "$UV_TOOL" = 1 ] && add "the KaroX program (uv tool karox6)"
LAUNCHERS=""; VENVS=""
if [ "$UV_TOOL" = 0 ]; then
    for name in karox karox6; do
        exe="$LOCAL_BIN/$name"
        [ -f "$exe" ] || continue
        LAUNCHERS="$LAUNCHERS$exe$NL"; add "launcher $exe"
        py=$(head -n 1 "$exe" 2>/dev/null | sed -n 's/^#!\(.*python[0-9.]*\)$/\1/p')
        venv=$([ -n "$py" ] && dirname "$(dirname "$py")" || true)
        if [ -n "$venv" ] && [ -f "$venv/pyvenv.cfg" ]; then
            case "$NL$VENVS" in *"$NL$venv$NL"*) ;; *) VENVS="$VENVS$venv$NL" ;; esac
        fi
    done
fi
[ -f "$HOME/karox6-venv/pyvenv.cfg" ] && case "$NL$VENVS" in *"$NL$HOME/karox6-venv$NL"*) ;; *) VENVS="$VENVS$HOME/karox6-venv$NL" ;; esac
OLD_IFS=$IFS; IFS=$NL
for venv in $VENVS; do
    case "$(basename "$venv")" in
        *karox*) add "older install $venv (the whole folder)" ;;
        *) add "the karox6 package inside $venv (the folder stays)" ;;
    esac
done
IFS=$OLD_IFS
DATA="${KAROX_HOME:-$HOME/.karox6}"
DATA_THERE=0
if [ -d "$DATA" ]; then
    FULL=$(cd -P "$DATA" 2>/dev/null && pwd -P)
    case "${FULL:+$(cd -P "$HOME" 2>/dev/null && pwd -P)}/" in
        / | "${FULL%/}"/*)  # KAROX_HOME is the home folder or above it
            warn "KAROX_HOME ($DATA) holds more than KaroX: that folder stays"
            KAROX_KEEP_DATA=1 ;;
    esac
fi
if [ -d "$DATA" ] && [ "${KAROX_KEEP_DATA:-0}" != 1 ]; then
    DATA_THERE=1
    add "data $DATA ($(du -sh "$DATA" 2>/dev/null | cut -f1): settings, saved API keys, sessions, logs)"
fi
# The program itself (a karox launcher, or python -m karox6), not a shell that mentions it.
RUNNING=$(ps -eo pid=,args= 2>/dev/null | awk -v me=$$ '
    $1 == me { next }
    { cmd = $2; sub(/.*\//, "", cmd) }
    cmd ~ /^karox6?$/ { print $1; next }
    cmd ~ /^python[0-9.]*$/ && (/ -m karox6( |$)/ || $3 ~ /(^|\/)karox6?$/) { print $1 }' \
    | tr '\n' ' ')

if [ -z "$PLAN" ]; then
    done_ "KaroX is not installed here; nothing to remove"; echo; exit 0
fi
printf '  %sThis removes:%s%s\n' "$BOLD" "$OFF" "$PLAN"
[ -n "$RUNNING" ] && { echo; warn "KaroX is running (a chat or /bridge); it will be stopped"; }
echo
if [ "${KAROX_UNINSTALL_YES:-0}" != 1 ]; then
    printf '  Remove all of this? [y/N] '
    # Under `curl ... | sh` stdin is the script: ask the terminal itself.
    if [ -r /dev/tty ]; then read -r answer </dev/tty || answer=""; else answer=""; fi
    case "$answer" in
        y|Y|yes|YES|д|да) ;;
        *) printf '  %sNothing was removed.%s\n\n' "$DIM" "$OFF"; exit 0 ;;
    esac
fi

FAILED=""
fail_() { FAILED="$FAILED
    - $1"; }
if [ -n "$RUNNING" ]; then
    # shellcheck disable=SC2086
    kill $RUNNING 2>/dev/null; sleep 1; kill -9 $RUNNING 2>/dev/null
    done_ "stopped the running KaroX"
fi
if [ "$UV_TOOL" = 1 ]; then
    "$UV" tool uninstall karox6 >/dev/null 2>&1 && done_ "removed the KaroX program" || fail_ "uv tool uninstall karox6"
fi
OLD_IFS=$IFS; IFS=$NL
for venv in $VENVS; do
    case "$(basename "$venv")" in
        *karox*) rm -rf "$venv" && done_ "removed $venv" || fail_ "$venv" ;;
        *) "$venv/bin/python" -m pip uninstall -y --quiet karox6 >/dev/null 2>&1 \
               && done_ "removed karox6 from $venv" || fail_ "karox6 in $venv" ;;
    esac
done
for exe in $LAUNCHERS; do
    [ -e "$exe" ] && { rm -f "$exe" && done_ "removed $exe" || fail_ "$exe"; }
done
IFS=$OLD_IFS
if [ "$DATA_THERE" = 1 ]; then
    [ -L "${DATA%/}" ] && rm -f "${DATA%/}"
    rm -rf "$FULL" && done_ "removed $DATA" || fail_ "$DATA"
fi

echo
if [ -n "$FAILED" ]; then
    warn "could not remove:$FAILED"
    printf '  %sClose every KaroX window and run this again.%s\n\n' "$DIM" "$OFF"
    exit 1
fi
printf '  %sKaroX is removed. To install it again:%s\n\n' "$BOLD" "$OFF"
printf '      %scurl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh%s\n\n' "$CYAN" "$OFF"
