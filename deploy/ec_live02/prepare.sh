#!/bin/bash
# Copy package binaries only. Never read terminal profiles, history, logs or account data.
set -euo pipefail
umask 077
if [ "$#" != 2 ]; then
  echo "Usage: $0 RUNTIME_PACKAGE_DIR MT4_PROGRAM_DIR" >&2
  exit 2
fi
pkg=$(realpath -e "$1")
bin=$(realpath -e "$2")
cd "$(dirname "$0")/../.."
root="$PWD/.local/ec_live02"
test -x "$pkg/opt/wine10/bin/wine64"
test -f "$bin/terminal.exe"
test -f "$bin/metaeditor.exe"
if test -e "$root/desktop/prefix10"; then
  echo "Existing Live02 prefix will not be overwritten" >&2
  exit 1
fi
mkdir -p "$root/runtime/ws" "$root/desktop"
chmod 700 "$root/runtime" "$root/runtime/ws" "$root/desktop"
for dir in opt/wine10 etc/xdg usr; do
  mkdir -p "$root/runtime/$dir"
  cp -a --reflink=auto "$pkg/$dir/." "$root/runtime/$dir/"
done
cd "$root/desktop"
for file in terminal.exe metaeditor.exe; do
  install -m 700 "$bin/$file" "$file"
  cmp "$bin/$file" "$file"
done
