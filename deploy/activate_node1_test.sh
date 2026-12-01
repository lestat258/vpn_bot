#!/usr/bin/env bash
# Start the isolated Telegram polling and callback services after moving the token.
set -euo pipefail
umask 077

[[ $EUID == 0 && $(hostname -s) == node1 ]] || {
    echo 'Запусти от root на node1.' >&2
    exit 1
}
app=/opt/vpn4us-test
domain=bot-test.vpn4us.ru
systemctl is-active --quiet vpn4us-test-admin.service
curl --noproxy '*' --resolve "$domain:8443:127.0.0.1" -fs --max-time 5 \
    "https://$domain:8443/health" >/dev/null

cd "$app"
runuser -u vpn4us-test -- env VPN4US_DATA_DIR=/var/lib/vpn4us-test/data VPN4US_PAYMENT_MODE=test \
    "$app/venv/bin/python" - <<'PY'
import sqlite3
from contextlib import closing
from urllib.parse import quote

import httpx

from encryption import decrypt
from payment_provider import yookassa_configured
from runtime_config import DB_PATH

with closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)) as db:
    settings = dict(db.execute("""
        SELECT key,value FROM settings WHERE key IN ('bot_token','admin_id','first_login')
    """))
if settings.get("first_login") == "true":
    raise SystemExit("Сначала смени пароль тестовой админки.")
admin = settings.get("admin_id") or ""
if not admin.isascii() or not admin.isdecimal() or int(admin) <= 0:
    raise SystemExit("Укажи числовой Telegram ID администратора в настройках.")
try:
    token = decrypt(settings.get("bot_token") or "")
    pay = yookassa_configured(DB_PATH)
    if not token:
        raise SystemExit("Добавь токен тестового бота в настройках.")
    url = "https://api.telegram.org/bot" + quote(token, safe=":")
    with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
        account = client.get(url+"/getMe")
        account.raise_for_status()
        webhook = client.get(url+"/getWebhookInfo")
        webhook.raise_for_status()
    if (account.json().get("result", {}).get("username") or "").casefold() != "lestat258_bot":
        raise SystemExit("Токен должен принадлежать @lestat258_bot.")
    if webhook.json().get("ok") is not True or webhook.json().get("result", {}).get("url"):
        raise SystemExit("Для токена задан Telegram webhook либо его состояние неизвестно.")
except Exception as exc:
    raise SystemExit(f"Подготовка остановлена: {type(exc).__name__}.") from None
print("Telegram: @lestat258_bot подтверждён, polling доступен.")
print("ЮKassa: тестовый магазин настроен." if pay else "ЮKassa: тестовый магазин ещё нужно добавить.")
PY

systemctl start vpn4us-test-webhook.service
ready=0
for attempt in {1..12}; do
    if curl --noproxy '*' -fs --max-time 2 http://127.0.0.1:18081/health >/dev/null; then
        ready=1
        break
    fi
    sleep 1
done
(( ready )) || { echo 'Локальный webhook не прошёл проверку.' >&2; exit 1; }
code=$(curl --noproxy '*' --resolve "$domain:8443:127.0.0.1" -sS --max-time 5 \
     -o /dev/null -w '%{http_code}' "https://$domain:8443/webhook/")
[[ $code == 405 ]] || { printf 'Webhook вернул HTTP %s на GET.\n' "$code" >&2; exit 1; }
systemctl start vpn4us-test-bot.service
sleep 4
systemctl is-active --quiet vpn4us-test-bot.service
invocation=$(systemctl show vpn4us-test-bot.service -p InvocationID --value)
[[ $invocation =~ ^[a-f0-9]{32}$ ]]
log=$(journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat)
if grep -qiE 'TelegramConflictError|terminated by other getUpdates' <<< "$log"; then
    systemctl stop vpn4us-test-bot.service
    echo 'Обнаружен другой обработчик Telegram polling. Тестовый бот остановлен.' >&2
    exit 1
fi
systemctl enable vpn4us-test-bot.service vpn4us-test-webhook.service
printf '@lestat258_bot: active\nWebhook: active, GET %s\n' "$code"
