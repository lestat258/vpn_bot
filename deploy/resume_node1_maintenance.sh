#!/usr/bin/env bash
# Install backup and reminder repair on node1 only.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 2 ]]
REPO=$(realpath -e "$1")
REV=$2
BASE=ea2153a665e4c3408b5d4e15ba6f44098994c20d
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
USER=vpn4us-test
BOT=vpn4us-test-bot.service
MARKER=/var/lib/vpn4us-updater/installed-revision
BACKUP_UNIT=vpn4us-test-db-backup
REMINDER_UNIT=vpn4us-test-expiry-reminders
FILES="handlers/admin.py backup_sender.py secure_backup_job.py expiry_reminders.py release_check.py"
JOBS="$BACKUP_UNIT $REMINDER_UNIT"

[[ "$REV" =~ ^[a-f0-9]{40}$ ]]
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
[[ "$REV" == 8fed784241eeed27ddc984b99b280574a2679cd3 ]]
git -C "$REPO" merge-base --is-ancestor "$BASE" "$REV"
git -C "$REPO" cat-file -e b00ac749374d230c03edfe02e3f05fb9789270fd^{commit}
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== TEST PREFLIGHT ==="
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
  [[ $(systemctl show "$unit" -p User --value) == "$USER" ]]
  pid=$(systemctl show "$unit" -p MainPID --value)
  /usr/bin/python3 - "$pid" "$DATA" <<'PY'
import sys
from pathlib import Path
pid, data = sys.argv[1:]
assert int(pid) > 0
env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
assert b"VPN4US_DATA_DIR=" + data.encode() in env
assert b"VPN4US_PAYMENT_MODE=test" in env
for item in env:
    if item.startswith(b"VPN4US_BACKUP_KEY_FILE="):
        assert item == b"VPN4US_BACKUP_KEY_FILE=" + (data + "/backup.key").encode()
PY
  echo "$unit: TEST"
done
[[ -z $(systemctl show "$BOT" -p TriggeredBy --value) ]]
systemctl is-active --quiet vpn4us-release-check.socket
[[ -f "$MARKER" && ! -L "$MARKER" && $(cat "$MARKER") == "$BASE" ]]
[[ -f "$DATA/data.db" && ! -L "$DATA/data.db" ]]
for job in $JOBS; do
  for suffix in service timer; do
    unit="$job.$suffix"
    if systemctl cat "$unit" >/dev/null 2>&1 || [[ -e "/etc/systemd/system/$unit" || -L "/etc/systemd/system/$unit" ]]; then
      echo "STOP: existing unit $unit"
      exit 1
    fi
  done
done
while IFS= read -r file; do
  if grep -Eq 'notification_manager|check_expiring_subscriptions|expiry_reminders|secure_backup_job|backup_sender|auto_renew.py' "$file"; then
    echo "STOP: existing scheduled test job: $file"
    exit 1
  fi
done < <(grep -rlF -e "$APP" -e "$DATA" /etc/systemd/system /etc/cron.d /etc/crontab /var/spool/cron/crontabs 2>/dev/null || true)

B=$(mktemp -d /root/vpn4us-test-maintenance.XXXXXXXX)
mkdir -p "$B/stage" "$B/original" "$B/test-data"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$B/stage"
cp -a "$MARKER" "$B/original/installed-revision"

echo "=== SOURCE CHECK ==="
for f in $FILES; do
  [[ ! -L "$APP/$f" ]]
  # The earlier maintenance patch was applied manually, but the checker was not.
  EXPECTED=b00ac749374d230c03edfe02e3f05fb9789270fd
  if [[ "$f" == release_check.py ]]; then EXPECTED=$BASE; fi
  [[ -f "$APP/$f" ]]
  git -C "$REPO" show "$EXPECTED:$f" | cmp -s - "$APP/$f"
  mkdir -p "$B/original/$(dirname "$f")"
  cp -a "$APP/$f" "$B/original/$f"
  echo "$f: OK"
done
for f in runtime_config.py db_snapshot.py backup_crypto.py encryption.py; do
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
done

echo "=== REGRESSIONS ==="
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_secure_backup_job test_expiry_reminders \
      test_release_check test_callback_navigation test_admin_form_navigation test_persistent_navigation test_payment_admin_view
  "$APP/venv/bin/python" -m py_compile handlers/admin.py backup_sender.py secure_backup_job.py expiry_reminders.py release_check.py
)

echo "=== ENCRYPTION KEY ==="
runuser -u "$USER" -- env VPN4US_DATA_DIR="$DATA" "$APP/venv/bin/python" - <<'PY'
import os, stat
from pathlib import Path
from cryptography.fernet import Fernet
data=Path(os.environ["VPN4US_DATA_DIR"])
key=data/"backup.key"
if key.is_symlink():
    raise RuntimeError("Backup key symlink refused")
if not key.exists():
    if any((data/"backups"/"secure").glob("db-*.enc")):
        raise RuntimeError("Existing archives require original backup key")
    fd=os.open(key,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as stream:
        stream.write(Fernet.generate_key()+b"\n")
        stream.flush()
        os.fsync(stream.fileno())
info=key.stat()
if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
    raise RuntimeError("Unsafe backup key permissions")
Fernet(key.read_bytes().strip())
print("Backup key: OK (not displayed)")
PY
install -m 0600 "$DATA/backup.key" "$B/backup.key.recovery"
echo "Local recovery key copy: $B/backup.key.recovery"

echo "=== PREPARE SYSTEMD ==="
for job in $JOBS; do
  script=secure_backup_job.py
  timeout=300
  if [[ "$job" == "$REMINDER_UNIT" ]]; then
    script=expiry_reminders.py
    timeout=900
  fi
  cat > "$B/$job.service" <<UNIT
[Unit]
Description=VPN4US test maintenance: $job
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=$USER
Group=$USER
WorkingDirectory=$APP
Environment=VPN4US_DATA_DIR=$DATA
Environment=VPN4US_PAYMENT_MODE=test
Environment=VPN4US_BACKUP_KEY_FILE=$DATA/backup.key
Environment=VPN4US_BACKUP_KEEP=14
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$APP/venv/bin/python $APP/$script
TimeoutStartSec=$timeout
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$DATA
UNIT
done

cat > "$B/$BACKUP_UNIT.timer" <<UNIT
[Unit]
Description=Daily encrypted VPN4US test backup
[Timer]
OnCalendar=*-*-* 03:00:00 Europe/Moscow
Persistent=true
AccuracySec=1min
[Install]
WantedBy=timers.target
UNIT
cat > "$B/$REMINDER_UNIT.timer" <<UNIT
[Unit]
Description=Hourly VPN4US test expiry reminders
[Timer]
OnCalendar=*-*-* 10..22:00:00 Europe/Moscow
Persistent=false
AccuracySec=1min
[Install]
WantedBy=timers.target
UNIT

systemd-analyze calendar '*-*-* 03:00:00 Europe/Moscow' '*-*-* 10..22:00:00 Europe/Moscow'
systemd-analyze verify "$B/$BACKUP_UNIT.service" "$B/$BACKUP_UNIT.timer" "$B/$REMINDER_UNIT.service" "$B/$REMINDER_UNIT.timer"

cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
APP=/opt/vpn4us-test
MARKER=/var/lib/vpn4us-updater/installed-revision
FILES="handlers/admin.py backup_sender.py secure_backup_job.py expiry_reminders.py release_check.py"
JOBS="vpn4us-test-db-backup vpn4us-test-expiry-reminders"
if [[ $# -eq 0 ]]; then
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
  for f in $FILES; do
    cmp -s "$APP/$f" "$B/stage/$f" || { echo "STOP: later source changes"; exit 1; }
  done
  cmp -s "$MARKER" "$B/new-revision"
  for job in $JOBS; do
    for suffix in service timer; do
      cmp -s "/etc/systemd/system/$job.$suffix" "$B/$job.$suffix"
    done
  done
fi
for job in $JOBS; do
  systemctl disable --now "$job.timer" 2>/dev/null || true
  systemctl stop "$job.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$job.timer" "/etc/systemd/system/$job.service"
done
systemctl stop vpn4us-test-bot.service
for f in $FILES; do
  if [[ -f "$B/original/$f" ]]; then
    cp -a "$B/original/$f" "$APP/$f"
  else
    rm -f "$APP/$f"
  fi
done
install -m 0644 "$B/original/installed-revision" "$MARKER"
systemctl daemon-reload
systemctl start vpn4us-test-bot.service
systemctl is-active vpn4us-test-bot.service
echo "ROLLBACK COMPLETED; database, delivery journal, encryption key and archives preserved."
ROLLBACK
chmod 700 "$B/rollback.sh"
printf '%s\n' "$REV" > "$B/new-revision"
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK FAILED"; fi; exit "$rc"' EXIT

echo "=== INSTALL TEST REPAIR ==="
systemctl stop "$BOT"
for f in $FILES; do
  if [[ -f "$APP/$f" ]]; then
    cp "$B/stage/$f" "$APP/$f"
  else
    install -m 0644 "$B/stage/$f" "$APP/$f"
  fi
  cmp -s "$B/stage/$f" "$APP/$f"
done
for job in $JOBS; do
  for suffix in service timer; do
    install -m 0644 "$B/$job.$suffix" "/etc/systemd/system/$job.$suffix"
  done
done
systemctl daemon-reload
systemctl start "$BOT"
sleep 4
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service vpn4us-release-check.socket; do
  systemctl is-active "$unit"
done

echo "=== REAL TEST BACKUP DELIVERY ==="
systemctl start "$BACKUP_UNIT.service"
(
  cd "$APP"
  runuser -u "$USER" -- env VPN4US_DATA_DIR="$DATA" PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - <<'PY'
import sqlite3,tempfile
from pathlib import Path
from contextlib import closing
from runtime_config import DATA_DIR,BACKUP_DIR
from backup_crypto import decrypt_snapshot
directory=Path(BACKUP_DIR)/"secure"
archive=max(directory.glob("db-*.enc"),key=lambda p:p.stat().st_mtime_ns)
assert archive.with_suffix(".sent").is_file()
with tempfile.TemporaryDirectory(dir=directory) as tmp:
    target=Path(tmp)/"verify.db"
    decrypt_snapshot(archive,target,DATA_DIR/"backup.key")
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
print("Encrypted backup: OK; Telegram API delivery confirmed; decryption and integrity: OK")
PY
)

echo "=== TEST REMINDER RECIPIENT CHECK ==="
(
  cd "$APP"
  runuser -u "$USER" -- env VPN4US_DATA_DIR="$DATA" PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - <<'PY'
import sqlite3
from contextlib import closing
from pathlib import Path
from runtime_config import DB_PATH
with closing(sqlite3.connect(Path(DB_PATH).as_uri()+"?mode=ro",uri=True)) as db:
    admin=int(db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()[0])
    assert admin > 0
    assert not db.execute("SELECT 1 FROM users WHERE telegram_id<>? LIMIT 1",(admin,)).fetchone(), "Test database contains non-admin users"
print("Test recipients: administrator only")
PY
)
echo "=== TEST REMINDER CYCLE ==="
systemctl start "$REMINDER_UNIT.service"
journalctl -u "$REMINDER_UNIT.service" -n 10 --no-pager -o cat | grep -F 'Expiry reminders:' | tail -1
systemctl enable --now "$BACKUP_UNIT.timer" "$REMINDER_UNIT.timer"
install -m 0644 "$B/new-revision" "$MARKER"
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service "$BACKUP_UNIT.timer" "$REMINDER_UNIT.timer"; do
  systemctl is-active "$unit"
done
trap - EXIT
systemctl list-timers "$BACKUP_UNIT.timer" "$REMINDER_UNIT.timer" --all --no-pager
echo "=== TEST MAINTENANCE INSTALLED ==="
echo "Commit: $REV"
echo "Backup: $B"
echo "Rollback: bash $B/rollback.sh"
