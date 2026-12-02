#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "${RUNTIME_DIRECTORY:?}"
export HOME="$PWD" XDG_CONFIG_HOME="$PWD/config" XDG_CACHE_HOME="$PWD/cache" XDG_RUNTIME_DIR="$PWD"
export DISPLAY="${DY_DISPLAY:-:66}" XAUTHORITY="$PWD/xauth"
python3 -c 'import secrets; print(secrets.token_urlsafe(6))' > view.pass
vncpasswd -f < view.pass > view.auth
touch "$XAUTHORITY"
xauth -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"
Xvnc "$DISPLAY" -desktop 'Douyin official login' -geometry 1280x840 -depth 24 -nolisten tcp -auth "$XAUTHORITY" -rfbport -1 -rfbunixpath "$PWD/view.sock" -rfbunixmode 0600 -SecurityTypes VncAuth -PasswordFile "$PWD/view.auth" -AcceptCutText=0 -SendCutText=0 >display.log 2>&1 &
display_pid=$!
trap 'kill "$display_pid" 2>/dev/null || true' EXIT
for n in {1..60}; do [[ -S view.sock ]] && break; kill -0 "$display_pid"; sleep .1; done
[[ -S view.sock ]]
exec "${DY_NATIVE_PYTHON:-/opt/chongxi-douyin-crawler/linux-venv/bin/python}" "$(dirname "$(realpath "$0")")/native_service.py"
