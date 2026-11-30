#!/usr/bin/env bash
# Deploy the reminder navigation changes only to the tested node1 application.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
BASE=8fed784241eeed27ddc984b99b280574a2679cd3
REV=9787e3f435415a0d5d9174c8dcce1c067955e061
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
BOT=vpn4us-test-bot.service
TIMER=vpn4us-test-expiry-reminders.timer
JOB=vpn4us-test-expiry-reminders.service
MARKER=/var/lib/vpn4us-updater/installed-revision
FILES=(expiry_reminders.py callback_navigation.py handlers/profile.py handlers/admin.py)

[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" merge-base --is-ancestor "$BASE" "$REV"
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== PREFLIGHT ==="
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
  pid=$(systemctl show "$unit" -p MainPID --value)
  /usr/bin/python3 - "$pid" "$DATA" <<'PY'
import sys
from pathlib import Path
pid, data = sys.argv[1:]
assert int(pid) > 0
env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
assert b"VPN4US_DATA_DIR=" + data.encode() in env
assert b"VPN4US_PAYMENT_MODE=test" in env
PY
done
[[ -z $(systemctl show "$BOT" -p TriggeredBy --value) ]]
[[ -f "$MARKER" && ! -L "$MARKER" && $(cat "$MARKER") == "$BASE" ]]
for unit in "$TIMER" vpn4us-test-db-backup.timer vpn4us-release-check.socket; do
  systemctl is-active --quiet "$unit"
done
[[ $(systemctl show "$JOB" -p User --value) == vpn4us-test ]]
[[ $(systemctl show "$JOB" -p WorkingDirectory --value) == "$APP" ]]
if systemctl is-active --quiet "$JOB"; then
  echo "STOP: reminder cycle currently running"
  exit 1
fi

B=$(mktemp -d /root/vpn4us-test-renew-notice.XXXXXXXX)
mkdir -p "$B/stage" "$B/original" "$B/test-data"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$B/stage"
cp -a "$MARKER" "$B/original/installed-revision"
echo "=== SOURCE CHECK ==="
for f in "${FILES[@]}"; do
  [[ -f "$APP/$f" && ! -L "$APP/$f" ]]
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
  mkdir -p "$B/original/$(dirname "$f")"
  cp -a "$APP/$f" "$B/original/$f"
  echo "$f: OK"
done
for f in handlers/payments.py subscription_renewal.py form_navigation.py screen_navigation.py; do
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
done
echo "=== OFFLINE REGRESSIONS ==="
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_expiry_reminders test_callback_navigation \
      test_renewal_checkout test_subscription_renewal test_persistent_navigation \
      test_admin_form_navigation test_secure_backup_job test_payment_admin_view
  "$APP/venv/bin/python" -m py_compile "${FILES[@]}"
)
cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
APP=/opt/vpn4us-test
MARKER=/var/lib/vpn4us-updater/installed-revision
FILES=(expiry_reminders.py callback_navigation.py handlers/profile.py handlers/admin.py)
if [[ $# -eq 0 ]]; then
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
  for f in "${FILES[@]}"; do
    cmp -s "$APP/$f" "$B/stage/$f" || { echo "STOP: later source changes"; exit 1; }
  done
  cmp -s "$MARKER" "$B/new-revision"
fi
systemctl stop vpn4us-test-expiry-reminders.timer
systemctl stop vpn4us-test-expiry-reminders.service
systemctl stop vpn4us-test-bot.service
for f in "${FILES[@]}"; do
  cp -a "$B/original/$f" "$APP/$f"
  cache="$APP/$(dirname "$f")/__pycache__"
  if [[ -d "$cache" && ! -L "$cache" ]]; then
    find "$cache" -maxdepth 1 -type f -name "$(basename "$f" .py).*.pyc" -delete
  fi
done
install -m 0644 "$B/original/installed-revision" "$MARKER"
systemctl start vpn4us-test-bot.service vpn4us-test-expiry-reminders.timer
systemctl is-active vpn4us-test-bot.service vpn4us-test-expiry-reminders.timer
echo "ROLLBACK COMPLETED; database and existing notices preserved."
ROLLBACK
chmod 700 "$B/rollback.sh"
printf '%s\n' "$REV" > "$B/new-revision"
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK FAILED"; fi; exit "$rc"' EXIT
echo "=== INSTALL ==="
systemctl stop "$TIMER"
# Wait for an already-running cycle to finish instead of interrupting a Telegram send.
for i in {1..120}; do
  if ! systemctl is-active --quiet "$JOB" && [[ $(systemctl show "$JOB" -p ActiveState --value) == inactive ]]; then break; fi
  sleep 1
done
[[ $(systemctl show "$JOB" -p ActiveState --value) == inactive ]]
systemctl stop "$BOT"
for f in "${FILES[@]}"; do
  cp "$B/stage/$f" "$APP/$f"
  cmp -s "$B/stage/$f" "$APP/$f"
  cache="$APP/$(dirname "$f")/__pycache__"
  if [[ -d "$cache" && ! -L "$cache" ]]; then
    find "$cache" -maxdepth 1 -type f -name "$(basename "$f" .py).*.pyc" -delete
  fi
  echo "$f: INSTALLED"
done
systemctl start "$BOT"
sleep 5
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service vpn4us-test-db-backup.timer vpn4us-release-check.socket; do
  systemctl is-active "$unit"
done
install -m 0644 "$B/new-revision" "$MARKER"
systemctl start "$TIMER"
systemctl is-active "$TIMER"
trap - EXIT
echo "=== TEST RENEWAL NOTICE UPDATE SUCCESS ==="
echo "Commit: $REV"
echo "Backup: $B"
echo "Rollback: bash $B/rollback.sh"
