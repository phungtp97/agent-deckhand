#!/usr/bin/env bash
# Idempotent installer for agent-deckhand (Ubuntu 24.04 amd64, or macOS).
# macOS: no apt step; uses a Flutter already on PATH (brew install --cask flutter) or skips Flutter.
# Every step checks current state first; a second run performs no changes.
# Env overrides: FLUTTER_ROOT, FLUTTER_TARBALL (pre-downloaded file), SKIP_APT=1, SKIP_FLUTTER=1
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FLUTTER_VERSION="3.50.3"
FLUTTER_SHA256="2e33e549e2dc61593bad95296ca55da2bae072c2d84e9c010d80a982037364ce"
FLUTTER_URL="https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_${FLUTTER_VERSION}-stable.tar.xz"
FLUTTER_ROOT="${FLUTTER_ROOT:-$HOME/.local/share/agent-deckhand/flutter}"
# Move an SDK installed under the pre-rename path instead of downloading it again.
LEGACY_FLUTTER_ROOT="$HOME/.local/share/flutter-mobile-worker/flutter"
if [ ! -d "$FLUTTER_ROOT" ] && [ -d "$LEGACY_FLUTTER_ROOT" ]; then
  mkdir -p "$(dirname "$FLUTTER_ROOT")" && mv "$LEGACY_FLUTTER_ROOT" "$FLUTTER_ROOT"
  echo "[install] moved Flutter SDK from $LEGACY_FLUTTER_ROOT to $FLUTTER_ROOT"
fi
changed=0
log(){ echo "[install] $*"; }
OS="$(uname -s)"
sha256_check(){ if command -v sha256sum >/dev/null; then sha256sum -c -; else shasum -a 256 -c -; fi; }
if [ "$OS" = Darwin ]; then
  SKIP_APT=1  # no apt on macOS; Python 3 and git come with the Xcode command line tools
  if [ "${SKIP_FLUTTER:-0}" != 1 ]; then
    SKIP_FLUTTER=1  # the pinned SDK below is the Linux build
    if command -v flutter >/dev/null 2>&1; then
      FLUTTER_ROOT="$(cd "$(dirname "$(python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$(command -v flutter)")")/.." && pwd)"
      log "macOS: using Flutter at $FLUTTER_ROOT"
    else
      log "macOS: Flutter not found; Flutter presets stay off (brew install --cask flutter to enable). Other stacks work."
    fi
  fi
elif ! command -v dpkg-query >/dev/null 2>&1; then
  log "no apt on this Linux; skipping system packages (install them from scripts/apt-packages.lock yourself)"
  SKIP_APT=1
fi

# 1. apt packages (exact versions from VERSIONS.lock; skip if already at that version)
if [ "${SKIP_APT:-0}" != 1 ]; then
  todo=()
  while read -r pkg ver; do
    [[ -z "$pkg" || "$pkg" == \#* ]] && continue
    cur="$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null || true)"
    [ "$cur" = "$ver" ] || todo+=("$pkg=$ver")
  done < "$HERE/scripts/apt-packages.lock"
  if [ ${#todo[@]} -gt 0 ]; then
    log "apt installing: ${todo[*]}"
    sudo apt-get update -qq
    # fall back to unpinned if the pinned version has left the archive
    sudo apt-get install -y --no-install-recommends "${todo[@]}" || {
      log "WARN pinned versions unavailable, retrying unpinned"
      sudo apt-get install -y --no-install-recommends "${todo[@]%%=*}"; }
    changed=1
  else log "apt: all pinned packages present"; fi
fi

# 2. Flutter SDK (pinned tarball + sha256)
if [ "${SKIP_FLUTTER:-0}" != 1 ]; then
  have="$(cat "$FLUTTER_ROOT/version" 2>/dev/null || true)"
  if [ "$have" != "$FLUTTER_VERSION" ]; then
    tb="${FLUTTER_TARBALL:-/tmp/flutter_${FLUTTER_VERSION}.tar.xz}"
    [ -f "$tb" ] || { log "downloading $FLUTTER_URL"; curl -fL -o "$tb" "$FLUTTER_URL"; }
    echo "$FLUTTER_SHA256  $tb" | sha256_check
    mkdir -p "$(dirname "$FLUTTER_ROOT")"; rm -rf "$FLUTTER_ROOT"
    tar -xJf "$tb" -C "$(dirname "$FLUTTER_ROOT")"
    changed=1
  else log "flutter $FLUTTER_VERSION present at $FLUTTER_ROOT"; fi
fi

# 3. Python venv with pinned deps
if [ ! -x "$HERE/.venv/bin/python" ]; then "${PYTHON:-python3}" -m venv "$HERE/.venv"; changed=1; fi
if ! "$HERE/.venv/bin/pip" freeze 2>/dev/null | sort | diff -q - <(sort "$HERE/requirements.txt") >/dev/null 2>&1; then
  "$HERE/.venv/bin/pip" install -q -r "$HERE/requirements.txt"; changed=1
else log "python deps match requirements.txt"; fi

# 4. Fixture app deps (flutter pub get is itself idempotent; regenerates linux/flutter/ephemeral)
if [ -x "$FLUTTER_ROOT/bin/flutter" ]; then
  ( cd "$HERE/app_fixture/flutter_hello" && "$FLUTTER_ROOT/bin/flutter" config --no-analytics >/dev/null 2>&1 || true
    "$FLUTTER_ROOT/bin/flutter" pub get --offline >/dev/null 2>&1 || "$FLUTTER_ROOT/bin/flutter" pub get >/dev/null 2>&1 ) \
    || log "WARN the Flutter fixture app's packages didn't resolve with this Flutter ($("$FLUTTER_ROOT/bin/flutter" --version 2>/dev/null | head -1)); only the fixture self-test is affected, your own Flutter projects work as before"
fi
echo "export FLUTTER_ROOT=$FLUTTER_ROOT" > "$HERE/.env.sh"
[ $changed = 0 ] && log "NO-OP: environment already matches pins" || log "done (changes applied)"

# 5. Readiness report (informational: never fails the install)
log "readiness check:"
PATH="$FLUTTER_ROOT/bin:$PATH" FLUTTER_ROOT="$FLUTTER_ROOT" "$HERE/deckhand" doctor \
  || log "WARN doctor could not run; check the Python venv above"
