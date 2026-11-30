#!/usr/bin/env bash
# Load a disposable migration snapshot into the dormant VPN4US admin on panel2.
set -euo pipefail
umask 077

[[ $# == 2 && $EUID == 0 ]] || {
    echo 'Укажи путь к тестовой базе и коммит VPN4US. Нужен root.' >&2
    exit 1
}
draft=$1
revision=$2
[[ $revision =~ ^[0-9a-f]{40}$ && $draft == /root/vpn4us-migration.*/data.db && -f $draft && ! -L $draft ]]

app=/opt/vpn4us
db=/var/lib/vpn4us/data/data.db
python=$app/venv/bin/python
baseline=459c04f39575e17098e3e4ce7d88fe39d61840c9
files=(admin_modules/broadcast.py admin_modules/users.py dashboard_metrics.py
       handlers/admin.py handlers/profile.py handlers/users.py keyboards/keyboards.py
       subscription_renewal.py utils/helpers.py)
[[ -f $db && ! -L $db && ! -e ${db%/*}/services.enabled ]]
for unit in vpn-bot.service vpn-webhook.service; do
    state=$(systemctl show "$unit" -p ActiveState --value)
    [[ $state == inactive || $state == failed ]] || {
        printf 'Остановлено: %s сейчас %s.\n' "$unit" "$state" >&2
        exit 1
    }
done
systemctl is-active --quiet vpn-admin.service
systemctl is-active --quiet yadreno-vpn.service

work=$(mktemp -d /root/vpn4us-admin-preview.XXXXXXXX)
trap 'rm -rf -- "$work/staged"' EXIT
mkdir "$work/staged" "$work/source-backup"
git archive "$revision" "${files[@]}" | tar -x --no-same-owner -C "$work/staged"
sources=()
for file in "${files[@]}"; do
    [[ -f $app/$file && ! -L $app/$file ]]
    if ! git show "$baseline:$file" | cmp -s - "$app/$file"; then
        printf 'Остановлено: текущий файл %s отличается от установленной версии.\n' "$file" >&2
        exit 1
    fi
    install -D -m 0644 "$app/$file" "$work/source-backup/$file"
    sources+=("$work/staged/$file")
done
"$python" -m py_compile "${sources[@]}"

cat > "$work/copy.py" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

def connect_readonly(path):
    return sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)

def copy(source, destination):
    with closing(connect_readonly(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit("Проверка целостности SQLite не пройдена.")

action, live, *args = sys.argv[1:]
if action == "prepare":
    draft, candidate, backup = args
    with closing(connect_readonly(live)) as current:
        for table in ("users", "subscriptions", "payments", "servers"):
            if current.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise SystemExit(f"В текущей админке уже есть данные в таблице {table}.")
        settings = current.execute("SELECT key, value FROM settings").fetchall()
        trial = dict(settings).get("trial_tariff_id")
    copy(live, backup)
    copy(draft, candidate)
    with closing(sqlite3.connect(candidate)) as prepared, prepared:
        existing_trial = prepared.execute("SELECT value FROM settings WHERE key='trial_tariff_id'").fetchone()
        if not existing_trial or trial != existing_trial[0]:
            raise SystemExit("Пробные тарифы в копии и текущей базе расходятся.")
        if prepared.execute("SELECT count(*) FROM subscriptions WHERE is_active=1 AND sub_url LIKE 'https://%'").fetchone()[0] == 0:
            raise SystemExit("В тестовой копии нет действующих подписок со ссылкой.")
        if prepared.execute("SELECT 1 FROM servers WHERE is_active<>0 OR trim(api_token)<>''").fetchone():
            raise SystemExit("Тестовая копия уже подключена к панели.")
        prepared.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", settings)
else:
    copy(args[0], live)
PY

stopped=0
changed=0
finish() {
    status=$?
    trap - EXIT
    if (( status != 0 && stopped )); then
        set +e
        printf 'Установка остановлена. Копии в %s\n' "$work" >&2
        if (( changed )); then
            systemctl stop vpn-admin.service
            "$python" "$work/copy.py" restore "$db" "$work/admin.before.db"
            rollback_status=$?
            for file in "${files[@]}"; do
                install -m 0644 "$work/source-backup/$file" "$app/$file" || rollback_status=1
            done
            (( rollback_status == 0 )) || echo 'Автоматическое восстановление завершилось с ошибкой.' >&2
        fi
        systemctl start vpn-admin.service
    fi
    rm -rf -- "$work/staged"
    exit "$status"
}

trap finish EXIT
systemctl stop vpn-admin.service
stopped=1
"$python" "$work/copy.py" prepare "$db" "$draft" "$work/admin.preview.db" "$work/admin.before.db"
changed=1
for file in "${files[@]}"; do
    install -m 0644 "$work/staged/$file" "$app/$file"
done
"$python" "$work/copy.py" apply "$db" "$work/admin.preview.db"
systemctl start vpn-admin.service
for attempt in {1..15}; do
    if curl --noproxy '*' -fs --max-time 2 http://127.0.0.1:8000/health >/dev/null; then
        break
    fi
    [[ $attempt -lt 15 ]]
    sleep 1
done
systemctl is-active --quiet yadreno-vpn.service
printf 'Тестовая база загружена. vpn-admin и yadreno-vpn активны.\nКопии: %s\n' "$work"
