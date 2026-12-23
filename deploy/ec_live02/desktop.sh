#!/bin/bash
set -euo pipefail
umask 077
root="$PWD/.local/ec_live02"
export DISPLAY=:84 XAUTHORITY="$root/desktop/.auth"
export PATH="$root/runtime/usr/bin:/usr/bin:/bin"
export LD_LIBRARY_PATH="$root/runtime/usr/lib/x86_64-linux-gnu"
export XDG_DATA_DIRS="$root/runtime/usr/share:/usr/share"
export XDG_CONFIG_DIRS="$root/runtime/etc/xdg:/etc/xdg"
export HOME="$root/desktop"
mkdir -p "$root/runtime/ws" "$HOME"
chmod 700 "$root/runtime/ws" "$HOME"
touch "$XAUTHORITY"
printf "add %s . %s\n" "$DISPLAY" "$(mcookie)" | xauth -f "$XAUTHORITY" -q
if [ -S "$root/runtime/ws/rfb.sock" ]; then unlink "$root/runtime/ws/rfb.sock"; fi
Xtigervnc "$DISPLAY" -geometry 1280x800 -depth 24 -auth "$XAUTHORITY" -nolisten tcp \
    -rfbport -1 -rfbunixpath "$root/runtime/ws/rfb.sock" -rfbunixmode 0600 -SecurityTypes None \
    -localhost -SendCutText=0 -AcceptCutText=0 -desktop EC-Live02 -NeverShared=1 &
xpid=$!
for n in {1..100}; do
    if [ -S "$root/runtime/ws/rfb.sock" ] && xdpyinfo >/dev/null 2>&1; then break; fi
    sleep .1
done
test -S "$root/runtime/ws/rfb.sock"
xdpyinfo >/dev/null
chmod 600 "$root/runtime/ws/rfb.sock"
openbox --sm-disable &
wait "$xpid"
