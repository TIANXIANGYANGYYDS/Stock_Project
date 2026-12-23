#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
if systemctl --user is-active --quiet ec02-terminal.service; then
  echo "Stop the Live02 terminal before compiling" >&2
  exit 1
fi
dest="$PWD/.local/ec_live02/desktop/prefix10/drive_c/Live02"
install -m 600 deploy/ec_live02/EC02Quotes.mq4 "$dest/MQL4/Experts"
sed 's/$/\r/' deploy/ec_live02/start.ini > "$dest/start.ini"
: > "$dest/compile-ec02.log"
bash deploy/ec_live02/wine.sh 'C:\Live02\metaeditor.exe' /portable '/compile:C:\Live02\MQL4\Experts\EC02Quotes.mq4' '/log:C:\Live02\compile-ec02.log' || true
iconv -f UTF-16 -t UTF-8 "$dest/compile-ec02.log" |tail -12
test -s "$dest/MQL4/Experts/EC02Quotes.ex4"
iconv -f UTF-16 -t UTF-8 "$dest/compile-ec02.log" |grep -q '0 errors, 0 warnings'
