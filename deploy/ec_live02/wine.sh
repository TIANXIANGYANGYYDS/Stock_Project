#!/bin/bash
set -euo pipefail
umask 077
root="$PWD/.local/ec_live02"
for n in {1..120}; do
    if [ -S "$root/runtime/ws/rfb.sock" ] && DISPLAY=:84 XAUTHORITY="$root/desktop/.auth" xdpyinfo >/dev/null 2>&1; then break; fi
    sleep .25
done
test -S "$root/runtime/ws/rfb.sock"
DISPLAY=:84 XAUTHORITY="$root/desktop/.auth" xdpyinfo >/dev/null
export DISPLAY=:84
exec /usr/bin/bwrap --unshare-user --unshare-pid --unshare-ipc --die-with-parent --new-session \
    --clearenv --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --symlink usr/bin /bin --symlink usr/sbin /sbin --ro-bind /etc/ssl /etc/ssl \
    --ro-bind /etc/fonts /etc/fonts --ro-bind /etc/resolv.conf /etc/resolv.conf \
    --ro-bind /etc/hosts /etc/hosts --ro-bind /etc/nsswitch.conf /etc/nsswitch.conf \
    --ro-bind /etc/localtime /etc/localtime --ro-bind /etc/ld.so.cache /etc/ld.so.cache \
    --ro-bind /etc/passwd /etc/passwd --ro-bind /etc/group /etc/group \
    --dev /dev --proc /proc --tmpfs /tmp --dir /tmp/.X11-unix \
    --ro-bind /tmp/.X11-unix/X84 /tmp/.X11-unix/X84 \
    --ro-bind "$root/runtime/opt/wine10" /opt/wine-stable \
    --bind "$root/desktop" /terminal --chdir /terminal \
    --setenv XAUTHORITY /terminal/.auth --setenv DISPLAY :84 --setenv HOME /terminal \
    --setenv USER ecuser --setenv LANG C.UTF-8 --setenv TZ Asia/Shanghai \
    --setenv PATH /opt/wine-stable/bin:/usr/bin:/bin --setenv WINEARCH win64 \
    --setenv WINEPREFIX /terminal/prefix10 --setenv WINEDLLOVERRIDES 'mscoree,mshtml=;winemenubuilder.exe=d' \
    --setenv WINEDEBUG -all /opt/wine-stable/bin/wine64 "$@"
