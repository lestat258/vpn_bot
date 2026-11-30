#!/usr/bin/env bash
# Production maintenance bootstrap, source-only, no payment or VPN configuration changes.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == panel2 && $# -eq 1 ]]
REPO=/root/vpn4us-setup
REV=$1
BASE=0087d5801affdf9c744f7a5aef9e5ab22501186e
APP=/opt/vpn4us
DATA=/var/lib/vpn4us/data
USER=vpn4us
BOT=vpn-bot.service
JOBS=(vpn4us-db-backup vpn4us-expiry-reminders)
FILES=(handlers/admin.py backup_sender.py secure_backup_job.py expiry_reminders.py callback_navigation.py handlers/profile.py)
[[ "$REV" == 3af39f8ac2e6da41e4db51c51a6ad76fc2d775a2 ]]
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" merge-base --is-ancestor "$BASE" "$REV"
exec 9>/run/vpn4us-release.lock
flock -n 9

echo "=== PRODUCTION PREFLIGHT ==="
for unit in "$BOT" vpn-admin.service vpn-webhook.service; do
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
assert b"VPN4US_PAYMENT_MODE=live" in env
assert b"VPN4US_REFUND_DISABLE_ACCESS=1" in env
for item in env:
    if item.startswith(b"VPN4US_BACKUP_KEY_FILE="):
        assert item == b"VPN4US_BACKUP_KEY_FILE=" + (data + "/backup.key").encode()
PY
  echo "$unit: LIVE / REFUND ACCESS ON"
done
[[ -f "$DATA/data.db" && ! -L "$DATA/data.db" ]]
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8000/health >/dev/null
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8081/health >/dev/null
for job in "${JOBS[@]}"; do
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
    echo "STOP: existing maintenance job: $file"
    exit 1
  fi
done < <(grep -rlF -e "$APP/" -e "$DATA" /etc/systemd/system /etc/cron.d /etc/crontab /var/spool/cron/crontabs 2>/dev/null || true)
TRIGGER=$(systemctl show "$BOT" -p TriggeredBy --value)
[[ -z "$TRIGGER" || "$TRIGGER" == vpn-bot.path ]]

B=$(mktemp -d /root/vpn4us-backups/panel2-maintenance.XXXXXXXX)
mkdir -p "$B/stage" "$B/original" "$B/test-data"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$B/stage"
echo "=== SOURCE CHECK ==="
for f in "${FILES[@]}"; do
  [[ ! -L "$APP/$f" ]]
  if git -C "$REPO" cat-file -e "$BASE:$f" 2>/dev/null; then
    [[ -f "$APP/$f" ]]
    git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
    mkdir -p "$B/original/$(dirname "$f")"
    cp -a "$APP/$f" "$B/original/$f"
  else
    [[ ! -e "$APP/$f" ]]
  fi
  echo "$f: OK"
done
for f in runtime_config.py db_snapshot.py backup_crypto.py encryption.py backup_manager.py handlers/payments.py subscription_renewal.py form_navigation.py screen_navigation.py; do
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
done

echo "=== OFFLINE REGRESSIONS ==="
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_secure_backup_job test_expiry_reminders \
      test_callback_navigation test_admin_form_navigation test_persistent_navigation test_payment_admin_view test_renewal_checkout test_subscription_renewal
  "$APP/venv/bin/python" -m py_compile "${FILES[@]}"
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
for job in "${JOBS[@]}"; do
  script=secure_backup_job.py
  timeout=300
  if [[ "$job" == vpn4us-expiry-reminders ]]; then
    script=expiry_reminders.py
    timeout=900
  fi
  cat > "$B/$job.service" <<UNIT
[Unit]
Description=VPN4US maintenance: $job
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=$USER
Group=$USER
WorkingDirectory=$APP
Environment=VPN4US_DATA_DIR=$DATA
Environment=VPN4US_PAYMENT_MODE=live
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

cat > "$B/vpn4us-db-backup.timer" <<'UNIT'
[Unit]
Description=Daily encrypted VPN4US backup
[Timer]
OnCalendar=*-*-* 03:00:00 Europe/Moscow
Persistent=true
AccuracySec=1min
[Install]
WantedBy=timers.target
UNIT
cat > "$B/vpn4us-expiry-reminders.timer" <<'UNIT'
[Unit]
Description=Hourly VPN4US expiry reminders
[Timer]
OnCalendar=*-*-* 10..22:00:00 Europe/Moscow
Persistent=false
AccuracySec=1min
[Install]
WantedBy=timers.target
UNIT
systemd-analyze calendar '*-*-* 03:00:00 Europe/Moscow' '*-*-* 10..22:00:00 Europe/Moscow'
systemd-analyze verify "$B/"*.service "$B/"*.timer

echo "=== PRE-UPDATE DATABASE SNAPSHOT ==="
(
  cd "$B/stage"
  "$APP/venv/bin/python" - "$DATA/data.db" "$B/data.before.db" <<'PY'
import sys
from db_snapshot import create_snapshot
create_snapshot(*sys.argv[1:])
print("SQLite backup: OK")
PY
)

: > "$B/active-paths"
if systemctl is-active --quiet vpn-bot.path; then
  echo vpn-bot.path > "$B/active-paths"
fi

cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == panel2 ]]
B=$(dirname "$(readlink -f "$0")")
APP=/opt/vpn4us
FILES=(handlers/admin.py backup_sender.py secure_backup_job.py expiry_reminders.py callback_navigation.py handlers/profile.py)
JOBS=(vpn4us-db-backup vpn4us-expiry-reminders)
if [[ $# -eq 0 ]]; then
  exec 9>/run/vpn4us-release.lock
  flock -n 9
  for f in "${FILES[@]}"; do
    cmp -s "$APP/$f" "$B/stage/$f" || { echo "STOP: later source changes"; exit 1; }
  done
  for job in "${JOBS[@]}"; do
    for suffix in service timer; do
      cmp -s "/etc/systemd/system/$job.$suffix" "$B/$job.$suffix"
    done
  done
fi
for job in "${JOBS[@]}"; do
  systemctl disable --now "$job.timer" 2>/dev/null || true
  systemctl stop "$job.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$job.timer" "/etc/systemd/system/$job.service"
done
while IFS= read -r unit; do systemctl stop "$unit"; done < "$B/active-paths"
systemctl stop vpn-bot.service
for f in "${FILES[@]}"; do
  if [[ -f "$B/original/$f" ]]; then
    cp -a "$B/original/$f" "$APP/$f"
  else
    rm -f "$APP/$f"
  fi
  cache="$APP/$(dirname "$f")/__pycache__"
  if [[ -d "$cache" && ! -L "$cache" ]]; then
    find "$cache" -maxdepth 1 -type f -name "$(basename "$f" .py).*.pyc" -delete
  fi
done
systemctl daemon-reload
systemctl start vpn-bot.service
while IFS= read -r unit; do systemctl start "$unit"; done < "$B/active-paths"
systemctl is-active vpn-bot.service vpn-admin.service vpn-webhook.service
echo "ROLLBACK COMPLETED; database, delivery journal, encryption key and archives preserved."
ROLLBACK
chmod 700 "$B/rollback.sh"
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK FAILED"; fi; exit "$rc"' EXIT

echo "=== INSTALL ==="
while IFS= read -r unit; do systemctl stop "$unit"; done < "$B/active-paths"
systemctl stop "$BOT"
for f in "${FILES[@]}"; do
  if [[ -f "$APP/$f" ]]; then
    cp "$B/stage/$f" "$APP/$f"
  else
    install -m 0644 "$B/stage/$f" "$APP/$f"
  fi
  cmp -s "$B/stage/$f" "$APP/$f"
  cache="$APP/$(dirname "$f")/__pycache__"
  if [[ -d "$cache" && ! -L "$cache" ]]; then
    find "$cache" -maxdepth 1 -type f -name "$(basename "$f" .py).*.pyc" -delete
  fi
  echo "$f: INSTALLED"
done
for job in "${JOBS[@]}"; do
  for suffix in service timer; do
    install -m 0644 "$B/$job.$suffix" "/etc/systemd/system/$job.$suffix"
  done
done
systemctl daemon-reload
systemctl start "$BOT"
while IFS= read -r unit; do systemctl start "$unit"; done < "$B/active-paths"
sleep 5
systemctl is-active "$BOT" vpn-admin.service vpn-webhook.service
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8000/health >/dev/null
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8081/health >/dev/null
echo "=== REAL BACKUP DELIVERY ==="
systemctl start vpn4us-db-backup.service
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
systemctl enable --now vpn4us-db-backup.timer
# Do not send customer reminders until the operator verifies the dry-run counts.
echo "=== REMINDER PREVIEW (READ ONLY) ==="
(
  cd "$APP"
  runuser -u "$USER" -- env VPN4US_DATA_DIR="$DATA" PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - <<'PY'
import sqlite3
from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone
from runtime_config import DB_PATH
from expiry_reminders import SQL, stage, KINDS
counts=dict.fromkeys(KINDS,0)
invalid=0
with closing(sqlite3.connect(Path(DB_PATH).as_uri()+"?mode=ro",uri=True)) as db:
    for row in db.execute(SQL):
        try:
            days=stage(row[2],datetime.now(timezone.utc))
        except (ValueError,TypeError):
            invalid+=1
            continue
        if days in counts:
            counts[days]+=1
print("Eligible by days:",counts)
print("Invalid date records:",invalid)
PY
)
systemctl is-active "$BOT" vpn-admin.service vpn-webhook.service vpn4us-db-backup.timer
trap - EXIT
echo "=== PRODUCTION MAINTENANCE INSTALLED ==="
echo "Commit: $REV"
echo "Backup: $B"
echo "Rollback: bash $B/rollback.sh"
echo "Reminder timer installed but not enabled; verify preview first."
