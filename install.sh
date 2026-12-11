#!/bin/sh
# KaroX installer for macOS and Linux. One line in a terminal:
#
#     curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
#
# Installs the newest KaroX release with uv (installed first when missing; uv brings its
# own Python, so nothing else is needed). Run it again to update. Options as environment
# variables: KAROX_VERSION=v6.0.0b2 picks a release; KAROX_REPO=owner/name another fork;
# KAROX_NO_MODIFY_PATH=1 leaves the shell profile alone.
set -eu

REPO="${KAROX_REPO:-kar0777/KaroX}"
if [ -t 1 ]; then
    DIM=$(printf '\033[2m'); GREEN=$(printf '\033[32m'); RED=$(printf '\033[31m')
    CYAN=$(printf '\033[36m'); BRAND=$(printf '\033[35m'); BOLD=$(printf '\033[1m'); OFF=$(printf '\033[0m')
else
    DIM=""; GREEN=""; RED=""; CYAN=""; BRAND=""; BOLD=""; OFF=""
fi
step() { printf '  %s> %s%s\n' "$DIM" "$1" "$OFF"; }
done_() { printf '  %s+ %s%s\n' "$GREEN" "$1" "$OFF"; }
fail() { printf '\n  %sx %s%s\n\n' "$RED" "$1" "$OFF" >&2; exit 1; }
fetch() {  # fetch URL -> stdout
    if command -v curl >/dev/null 2>&1; then curl -fsSL -H "User-Agent: karox-installer" "$1"
    elif command -v wget >/dev/null 2>&1; then wget -qO- --header="User-Agent: karox-installer" "$1"
    else fail "neither curl nor wget is installed"; fi
}

printf '\n  %sKaroX%s  %sinstaller%s\n\n' "$BRAND$BOLD" "$OFF" "$DIM" "$OFF"

# 1. The release: the newest one, or KAROX_VERSION.
step "looking up the release"
if [ -n "${KAROX_VERSION:-}" ]; then
    API="https://api.github.com/repos/$REPO/releases/tags/$KAROX_VERSION"
else
    API="https://api.github.com/repos/$REPO/releases/latest"
fi
JSON=$(fetch "$API") || fail "cannot read the release from GitHub ($API)"
TAG=$(printf '%s' "$JSON" | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1)
WHEEL=$(printf '%s' "$JSON" | grep -o '"browser_download_url": *"[^"]*karox6-[^"]*\.whl"' \
    | sed 's/.*"\(https[^"]*\)"/\1/' | head -n 1)
[ -n "$WHEEL" ] || fail "release ${TAG:-?} has no karox6 wheel"
done_ "release $TAG"

# 2. uv: the installer and the Python it needs.
LOCAL_BIN="$HOME/.local/bin"
find_uv() {
    if command -v uv >/dev/null 2>&1; then command -v uv; return; fi
    for c in "$LOCAL_BIN/uv" "$HOME/.cargo/bin/uv"; do [ -x "$c" ] && { echo "$c"; return; }; done
    return 1
}
UV=$(find_uv) || {
    step "installing uv (the Python package installer, from astral.sh)"
    fetch https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 \
        || fail "could not install uv; install it by hand: https://docs.astral.sh/uv/"
    UV=$(find_uv) || fail "uv was installed but cannot be found; open a new terminal and run this again"
}
done_ "uv $("$UV" --version | sed 's/^uv //')"
BIN=$("$UV" tool dir --bin 2>/dev/null || true)
[ -n "$BIN" ] && LOCAL_BIN="$BIN"

# 3. KaroX itself (Python 3.12+ comes with uv when the machine has none).
step "installing KaroX $TAG"
OUT=$("$UV" tool install --force --python ">=3.12" "karox6 @ $WHEEL" 2>&1) \
    || fail "uv could not install KaroX:
$OUT"
[ "${KAROX_NO_MODIFY_PATH:-0}" = 1 ] || "$UV" tool update-shell >/dev/null 2>&1 || true
KAROX="$LOCAL_BIN/karox"
[ -x "$KAROX" ] || KAROX=$(command -v karox || true)
VERSION=$([ -n "$KAROX" ] && "$KAROX" --version 2>/dev/null | sed 's/^karox //' || true)
[ -n "$VERSION" ] || fail "KaroX was installed but does not start; run: $UV tool install --force karox6"
done_ "KaroX $VERSION"

printf '\n  %sReady. Start KaroX in your project folder:%s\n\n' "$BOLD" "$OFF"
printf '      %skarox%s\n\n' "$CYAN" "$OFF"
case ":$PATH:" in
    *":$LOCAL_BIN:"*) ;;
    *) printf '  %s(open a new terminal first, or run: export PATH="%s:$PATH")%s\n' "$DIM" "$LOCAL_BIN" "$OFF" ;;
esac
printf '  %sThe first start asks for a provider, a model and its API key, then you type a task.%s\n' "$DIM" "$OFF"
printf '  %sIn the chat, /bridge connects ChatGPT or Claude to this computer.%s\n' "$DIM" "$OFF"
printf '  %sRemove KaroX:  karox uninstall%s\n\n' "$DIM" "$OFF"
