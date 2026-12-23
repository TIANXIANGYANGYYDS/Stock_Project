#!/bin/bash
# Initialize only a blank installation. A configured installation is left untouched.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
desktop="$PWD/.local/ec_live02/desktop"
dest="$desktop/prefix10/drive_c/Live02"
test -x "$desktop/terminal.exe" && test -x "$desktop/metaeditor.exe" || exit 1
test ! -e "$dest" || exit 1
systemctl --user start ec02-desktop.service
if [ ! -d "$desktop/prefix10/drive_c" ]; then
  bash deploy/ec_live02/wine.sh wineboot.exe -i
fi
test -d "$desktop/prefix10/drive_c"
mkdir -p "$dest/MQL4/Experts" "$dest/MQL4/Files/EC02"
mv "$desktop/terminal.exe" "$desktop/metaeditor.exe" "$dest"
bash deploy/ec_live02/compile.sh
