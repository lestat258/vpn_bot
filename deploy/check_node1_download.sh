#!/usr/bin/env bash
# Test downloader and verify the installed V3, without deploying new sources.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
REV=146b3259355f0e4024702ce90073d6e11e233bbd
V3=bdb0cac82df674e31d065de5e7e601e96314da6b
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
STATE=/var/lib/vpn4us-updater
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" cat-file -e "$REV^{commit}"
echo "=== V3 ACCEPTANCE ==="
[[ $(cat "$STATE/installed-revision") == "$V3" ]]
[[ ! -e "$STATE/operation.json" ]]
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in vpn4us-test-db-backup.timer vpn4us-test-expiry-reminders.timer \
  vpn4us-release-check.socket vpn4us-release-control.socket \
  vpn4us-test-update-notices.timer vpn4us-test-release-watch.timer; do
  echo "$unit: $(systemctl is-active "$unit")"
  systemctl is-active --quiet "$unit"
done
for file in handlers/admin.py release_control_client.py release_history.py release_watch.py; do
  git -C "$REPO" show "$V3:$file" | cmp -s - "$APP/$file"
done
/usr/bin/python3 - "$STATE" "$DATA" "$V3" <<'PY'
import json,sqlite3,sys
from pathlib import Path
from contextlib import closing
state,data=map(Path,sys.argv[1:3])
target=sys.argv[3]
result=json.loads((state/"control-result.json").read_text())
assert result=={"action":"install","revision":target,"state":"succeeded"}, "V3 install not confirmed"
events=[]
for p in (state/"notice-outbox").glob("*.json"):
    event=json.loads(p.read_bytes())
    if event["action"]=="install" and event["revision"]==target and event["installed"]==target and event["outcome"]=="succeeded":
        events.append(event)
assert events, "V3 completion event missing"
event=max(events,key=lambda e:e["at"])
with closing(sqlite3.connect((data/"updater-notices.db").as_uri()+"?mode=ro",uri=True)) as db:
    delivery=db.execute("SELECT state FROM deliveries WHERE id=?",(event["id"],)).fetchone()
assert delivery==("sent",), "V3 Telegram delivery not confirmed"
print("V3 installed and completion notification delivered")
PY
echo "=== LIVE READ-ONLY WATCH CYCLE ==="
systemctl start vpn4us-test-release-watch.service
journalctl -u vpn4us-test-release-watch.service -n 8 --no-pager -o cat
echo "=== HISTORY ==="
(
  cd "$APP"
  runuser -u vpn4us-test -- env VPN4US_DATA_DIR="$DATA" VPN4US_PAYMENT_MODE=test \
    PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - <<'PY'
from release_history import load,page
events=load()
print(page(events,0)[0])
assert events
PY
)
T=$(mktemp -d /root/vpn4us-download-tests.XXXXXXXX)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/source" "$T/data"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$T/source"
cd "$T/source"
echo "=== DOWNLOADER OFFLINE REGRESSIONS ==="
unshare --net -- env -i PATH=/usr/bin:/bin HOME="$T" VPN4US_DATA_DIR="$T/data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_signed_release test_release_check \
    test_release_engine test_release_control test_release_completion test_release_download
/usr/bin/python3 -m py_compile release_bundle.py release_download.py
echo "=== V3 AND DOWNLOAD REGRESSIONS PASSED ==="
