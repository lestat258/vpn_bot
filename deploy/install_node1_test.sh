#!/usr/bin/env bash
# Standalone VPN4US test environment next to an existing VPN install.
set -euo pipefail
umask 022

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

[[ $EUID == 0 && $# == 0 ]] || fail 'Запусти скрипт от root.'
[[ $(hostname -s) == node1 ]] || fail 'Эта команда предназначена для node1.'
source_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/vpn4us-test
data=/var/lib/vpn4us-test/data
account=vpn4us-test
admin_port=18000
webhook_port=18081
test_domain=bot-test.vpn4us.ru

[[ ! -e $app && ! -L $app && ! -e ${data%/*} && ! -L ${data%/*} ]] ||
    fail 'Каталог тестового экземпляра уже существует.'
if id "$account" >/dev/null 2>&1; then
    fail 'Пользователь vpn4us-test уже существует.'
fi
for component in admin bot webhook; do
    unit=vpn4us-test-$component.service
    if systemctl cat "$unit" >/dev/null 2>&1; then
        fail "Служба $unit уже существует."
    fi
done
sockets=$(ss -H -ltn "( sport = :$admin_port or sport = :$webhook_port )")
[[ -z $sockets ]] || fail "Порт $admin_port или $webhook_port уже занят."
git -C "$source_dir" diff --quiet HEAD --
git -C "$source_dir" cat-file -e HEAD:refund_access.py

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
python_bin=
for candidate in python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null &&
        "$candidate" -c 'import sys, ensurepip, venv; sys.exit(sys.version_info < (3, 11))' 2>/dev/null &&
        "$candidate" -m venv "$tmp/probe-$candidate" 2>/dev/null; then
        python_bin=$(command -v "$candidate")
        break
    fi
done

if [[ -z $python_bin ]]; then
    if ! python3 -m venv "$tmp/bootstrap" 2>/dev/null; then
        export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
        apt-get update
        apt-get install -y --no-install-recommends python3-venv
        python3 -m venv "$tmp/bootstrap"
    fi
    "$tmp/bootstrap/bin/python" -m pip install --quiet --only-binary=:all: uv
    export UV_PYTHON_INSTALL_DIR=/opt/vpn4us-test-python UV_PYTHON_INSTALL_BIN=0
    "$tmp/bootstrap/bin/uv" python install 3.12
    python_bin=$("$tmp/bootstrap/bin/uv" python find --managed-python 3.12)
    [[ $python_bin == /opt/vpn4us-test-python/* ]] || fail 'Не найден тестовый Python 3.12.'
fi

install -d -m 0755 "$app"
git -C "$source_dir" archive HEAD | tar -x --no-same-owner -C "$app"
"$python_bin" -m venv "$app/venv"
"$app/venv/bin/python" -m pip install --quiet -r "$app/requirements.txt"
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$account"
install -d -m 0755 "${data%/*}"
install -d -o "$account" -g "$account" -m 0700 "$data"

cd "$app"
password=$(runuser -u "$account" -- env VPN4US_DATA_DIR="$data" VPN4US_PAYMENT_MODE=test \
    "$app/venv/bin/python" - <<'PY'
import secrets
import admin_password

from database import get_db, init_db

password = secrets.token_urlsafe(24)
init_db()
with get_db() as conn:
    conn.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", [
        ("admin_username", "admin"), ("admin_password", admin_password.encode(password)), ("first_login", "true"),
    ])
print(password)
PY
)

for component in admin bot webhook; do
    unit=/etc/systemd/system/vpn4us-test-$component.service
    cat > "$unit" <<EOF
[Unit]
Description=VPN4US test $component
After=network-online.target
Wants=network-online.target

[Service]
User=$account
WorkingDirectory=$app
UMask=0077
Environment=VPN4US_DATA_DIR=$data
Environment=VPN4US_PAYMENT_MODE=test
Environment=VPN4US_ADMIN_BIND=127.0.0.1
Environment=VPN4US_ADMIN_PORT=$admin_port
Environment=VPN4US_ADMIN_ALLOWED_HOSTS=$test_domain,localhost,127.0.0.1
Environment=VPN4US_WEBHOOK_BIND=127.0.0.1
Environment=VPN4US_WEBHOOK_PORT=$webhook_port
Environment=VPN4US_REFUND_DISABLE_ACCESS=1
ExecStart=$app/venv/bin/python $app/$component.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    chmod 0644 "$unit"
done
systemctl daemon-reload
systemctl enable --now vpn4us-test-admin.service
for attempt in {1..20}; do
    if curl --noproxy '*' --fail --silent --max-time 2 "http://127.0.0.1:$admin_port/health" >/dev/null; then
        break
    fi
    [[ $attempt -lt 20 ]] || fail 'Локальная админка не прошла проверку /health.'
    sleep 1
done
printf '\nАдминка: http://127.0.0.1:%s\nWebhook: порт %s, ожидает настройки\nЮKassa: test\n' \
       "$admin_port" "$webhook_port"
printf '\n=== ДАННЫЕ ДЛЯ ПЕРВОГО ВХОДА ===\nЛогин: admin\nВременный пароль: %s\n' "$password"
