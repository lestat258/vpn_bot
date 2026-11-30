#!/usr/bin/env bash
# Node1 only: verify V4, regress V5, and rotate the disposable TEST trust pin.
# V5 is downloaded from GitHub; no bot code or services are changed by staging.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
BASE=4fbd54e0428415546e5a7b933de0b3b0c86824bc
TARGET=ee4bd3dad9dfa4f214183b39659e3403e2f068ff
HELPER=/usr/local/lib/vpn4us-updater
ENGINE=146b3259355f0e4024702ce90073d6e11e233bbd
APP=/opt/vpn4us-test
STATE=/var/lib/vpn4us-updater
DATA=/var/lib/vpn4us-test/data
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" merge-base --is-ancestor "$BASE" "$TARGET"
echo "=== V4 ACCEPTANCE ==="
if [[ $(cat "$STATE/installed-revision") != "$BASE" ]]; then
  echo "STOP: install V4 (4fbd54e04284) via Telegram first; no changes made."
  exit 1
fi
[[ $(cat "$STATE/approved-revision") == "$BASE" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in vpn4us-release-control.socket vpn4us-release-check.socket \
    vpn4us-test-update-notices.timer vpn4us-test-release-watch.timer \
    vpn4us-test-release-download.timer vpn4us-test-db-backup.timer \
    vpn4us-test-expiry-reminders.timer; do
  systemctl is-active --quiet "$unit"
done
for dir in "$STATE" "$STATE/packages" "$STATE/download-repo.git" "$HELPER" "$APP"; do
  [[ -d "$dir" && ! -L "$dir" && $(stat -c %u "$dir") == 0 ]]
  [[ $((8#$(stat -c %a "$dir") & 022)) -eq 0 ]]
done
for f in release_manifest.py release_bundle.py release_download.py release_control.py release_engine.py release_transaction.py release_node1.py; do
  [[ -f "$HELPER/$f" && ! -L "$HELPER/$f" ]]
  git -C "$REPO" show "$ENGINE:$f" | cmp -s - "$HELPER/$f"
done
for f in callback_navigation.py handlers/admin.py release_watch.py release_probe.py; do
  [[ -f "$APP/$f" && ! -L "$APP/$f" ]]
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
done
for f in "$STATE/download.lock" "$STATE/control.lock" /run/vpn4us-test-release.lock; do
  [[ -f "$f" && ! -L "$f" && $(stat -c %u "$f") == 0 ]]
done
B=$(mktemp -d /root/vpn4us-test-notice-button.XXXXXXXX)
mkdir -p "$B/source" "$B/test-data"
git -C "$REPO" archive "$TARGET" | tar -x --no-same-owner -C "$B/source"
echo "=== OFFLINE REGRESSIONS ==="
(
  cd "$B/source"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_release_watch_history test_release_control_client \
      test_release_check test_callback_navigation test_admin_form_navigation test_persistent_navigation \
      test_expiry_reminders test_renewal_checkout
  "$APP/venv/bin/python" -m py_compile callback_navigation.py handlers/admin.py release_watch.py
)
cat > "$B/new-public.pem" <<'KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEADZcoLv+5ZA3DPFGed/PiDxlrpcqrfSmL019f2lTqaLU=
-----END PUBLIC KEY-----
KEY
echo "=== DOWNLOAD AND VERIFY V5 ==="
# Lock in the same order as the downloader. Never replace a pin during installation.
exec 7<>"$STATE/download.lock"
flock -n 7 || { echo "STOP: downloader busy; retry"; exit 1; }
exec 8<>"$STATE/control.lock"
flock -n 8 || { echo "STOP: updater busy; retry"; exit 1; }
exec 9<>/run/vpn4us-test-release.lock
flock -n 9 || { echo "STOP: deployment busy; retry"; exit 1; }
(
  cd "$HELPER"
  PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$B" "$BASE" "$TARGET" <<'PY'
import os,json,shutil,sqlite3,sys,tempfile
from pathlib import Path
from contextlib import closing
from release_engine import Engine
from release_node1 import APP,STATE,DB,NodeServices
from release_control import Controller,trusted_file
from release_download import fetch_bundle,verify_staged,sync_tree
from release_bundle import unpack
import release_transaction as tx
from release_manifest import require

backup=Path(sys.argv[1]); base,target=sys.argv[2:]
pin=trusted_file(STATE/"test-public.pem")
approved=trusted_file(STATE/"approved-revision")
old_pin=pin.read_bytes(); old_approval=approved.read_bytes()
require(old_pin.strip()==b"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA522X2auIWLhY+9asOvqqy8SU54A4WWLGdCAdj41hF14=\n-----END PUBLIC KEY-----","Unexpected old test public key")
engine=Engine(app=APP,state=STATE,db=DB,public_key=backup/"new-public.pem",channel="test",
              services=NodeServices(),lock_path="/run/vpn4us-test-release.lock")
controller=Controller(engine)
engine.refuse_pending()
require(engine.revision()==base and controller.candidate()==base,"V4 not installed")
require(controller.last_result()=={"action":"install","revision":base,"state":"succeeded"},"V4 install not confirmed")
events=[]
for p in (STATE/"notice-outbox").glob("*.json"):
    event=json.loads(p.read_bytes())
    if event["action"]=="install" and event["revision"]==base and event["installed"]==base and event["outcome"]=="succeeded":
        events.append(event)
require(bool(events),"V4 completion event missing")
event=max(events,key=lambda e:e["at"])
journal=Path("/var/lib/vpn4us-test/data/updater-notices.db")
with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True)) as db:
    delivery=db.execute("SELECT state FROM deliveries WHERE id=?",(event["id"],)).fetchone()
require(delivery==("sent",),"V4 completion notice not confirmed")
packages=tx.trusted_directory(STATE/"packages")
destination=packages/target
require(not destination.exists() and not destination.is_symlink(),"V5 package already exists")
actual,bundle=fetch_bundle(STATE/"download-repo.git","test")
require(actual==target,"Unexpected published version")
with tempfile.TemporaryDirectory(prefix=".download-",dir=packages) as tmp:
    package=Path(tmp)/"package"
    unpack(bundle,package)
    manifest=verify_staged(controller,package,target,base)
    require({e["path"] for e in manifest["files"]}=={"callback_navigation.py","handlers/admin.py","release_watch.py"},"Unexpected V5 file list")
    tx.atomic_write(backup/"old-public.pem",old_pin)
    tx.atomic_write(backup/"old-approval",old_approval)
    sync_tree(package)
    moved=False
    try:
        os.rename(package,destination)
        moved=True
        tx.sync_directory(packages)
        tx.atomic_write(pin,(backup/"new-public.pem").read_bytes(),0o644)
        tx.atomic_write(approved,(target+"\n").encode())
    except BaseException:
        tx.atomic_write(pin,old_pin,0o644)
        tx.atomic_write(approved,old_approval)
        if moved:
            shutil.rmtree(destination)
            tx.sync_directory(packages)
        raise
print("V5 package staged; signature and installed sources verified")
PY
)
flock -u 9
flock -u 8
flock -u 7
echo "=== APPROVED V5 ==="
(
  cd "$APP"
  runuser -u vpn4us-test -- env PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - "$BASE" "$TARGET" <<'PY'
import asyncio,sys
import release_control_client as client
data=asyncio.run(client.query())
assert data["state"]=="ready",data
assert data["installed"]==sys.argv[1] and data["candidate"]==sys.argv[2]
assert data["installable"] and not data["recovery_required"]
print(client.describe(data))
PY
)
echo "=== V5 NOTICE BUTTON READY FOR TELEGRAM INSTALL ==="
echo "Installed: $BASE"
echo "Approved: $TARGET"
echo "Previous public key and approval backup: $B"
