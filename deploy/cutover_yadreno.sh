#!/usr/bin/env bash
# Cut over the prepared panel2 deployment to the existing Telegram bot identity.
set -euo pipefail
umask 077

[[ $EUID == 0 && $# == 1 ]] || { echo 'Нужен root и путь к резервной копии старой админки.' >&2; exit 1; }
baseline=$1
[[ -f $baseline ]]
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/vpn4us
data=/var/lib/vpn4us/data
python=$app/venv/bin/python
domain=bot2.vpn4us.ru
marker=$data/services.enabled
services=(vpn-admin.service vpn-webhook.service vpn-bot.service)
dropin_name=90-yadreno-live.conf

exec 9>/run/vpn4us-yadreno-cutover.lock
flock -n 9
[[ ! -e $marker && ! -L $marker ]]
systemctl is-active --quiet yadreno-vpn.service
systemctl is-active --quiet vpn-admin.service
[[ -z $(systemctl show yadreno-vpn.service -p TriggeredBy --value) ]]
[[ $(systemctl is-enabled yadreno-vpn.service) == enabled ]]
for unit in vpn-bot.service vpn-webhook.service; do
    [[ $(systemctl show "$unit" -p ActiveState --value) == inactive ]]
done
for unit in vpn-bot.path vpn-webhook.path; do
    systemctl is-enabled --quiet "$unit"
    systemctl is-active --quiet "$unit"
done
for unit in "${services[@]}"; do
    config=/etc/systemd/system/$unit.d/$dropin_name
    [[ ! -e $config && ! -L $config ]]
done
nginx -t
curl --noproxy '*' --resolve "$domain:443:127.0.0.1" -fs --max-time 5 \
    "https://$domain/" >/dev/null

backup=$(mktemp -d /root/vpn4us-cutover.XXXXXXXX)
printf 'Резервные копии переключения: %s\n' "$backup"
frozen=0
old_disabled=0
mutating_bot=0
finish() {
    status=$?
    trap - EXIT
    if (( status != 0 && frozen )); then
        set +e
        if (( mutating_bot )); then
            echo 'VPN4US уже пытался принимать обновления. YadrenoVPN оставлен остановленным для сверки.' >&2
        else
            rollback_error=0
            systemctl stop vpn-webhook.service || rollback_error=1
            for unit in "${services[@]}"; do
                rm -f -- "/etc/systemd/system/$unit.d/$dropin_name" || rollback_error=1
            done
            systemctl daemon-reload || rollback_error=1
            systemctl restart vpn-admin.service || rollback_error=1
            if (( old_disabled )); then
                systemctl enable yadreno-vpn.service || rollback_error=1
            fi
            systemctl start yadreno-vpn.service || rollback_error=1
            if (( rollback_error )); then
                echo 'Автоматический возврат требует проверки.' >&2
            else
                echo 'YadrenoVPN снова запущен.' >&2
            fi
        fi
        printf 'Резервные копии: %s\n' "$backup" >&2
    fi
    exit "$status"
}
trap finish EXIT

systemctl stop yadreno-vpn.service
frozen=1
[[ $(systemctl show yadreno-vpn.service -p ActiveState --value) == inactive ]]
cd "$root"
export PYTHONPATH="$root:$app" VPN4US_DATA_DIR="$data" VPN4US_PAYMENT_MODE=live
"$python" -m deploy.verify_yadreno_cutover --baseline "$baseline"

"$python" - "$backup" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

directory = Path(sys.argv[1])
for path, name in (
    ("/root/YadrenoVPN/database/vpn_bot.db", "yadreno.db"),
    ("/var/lib/vpn4us/data/data.db", "vpn4us.db"),
):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as src, \
         closing(sqlite3.connect(directory / name)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit("Проверка резервной копии завершилась ошибкой.")
PY

old_disabled=1
systemctl disable yadreno-vpn.service
for unit in "${services[@]}"; do
    directory=/etc/systemd/system/$unit.d
    install -d -m 0755 "$directory"
    printf '[Service]\nEnvironment=VPN4US_PAYMENT_MODE=live\n' > "$directory/$dropin_name"
done
systemctl daemon-reload
for unit in "${services[@]}"; do
    environment=$(systemctl show "$unit" -p Environment --value)
    [[ " $environment " == *' VPN4US_PAYMENT_MODE=live '* ]]
done

systemctl restart vpn-admin.service
systemctl start vpn-webhook.service
wait_http() {
    local destination=$1
    for attempt in {1..15}; do
        if curl --noproxy '*' -fs --max-time 2 "$destination" >/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}
wait_http http://127.0.0.1:8000/health
wait_http http://127.0.0.1:8081/health
status=$(curl --noproxy '*' --resolve "$domain:443:127.0.0.1" -sS --max-time 5 \
         -o /dev/null -w '%{http_code}' "https://$domain/webhook/")
[[ $status == 405 ]]

mutating_bot=1
systemctl start vpn-bot.service
sleep 6
systemctl is-active --quiet vpn-bot.service
invocation=$(systemctl show vpn-bot.service -p InvocationID --value)
[[ $invocation =~ ^[a-f0-9]{32}$ ]]
startup_log=$(journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat)
if grep -qiE 'TelegramConflictError|terminated by other getUpdates' <<< "$startup_log"; then
    echo 'Telegram обнаружил другой процесс polling.' >&2
    exit 1
fi
install -o vpn4us -g vpn4us -m 0600 /dev/null "$marker"

for unit in "${services[@]}" yadreno-vpn.service; do
    printf '%s: %s\n' "$unit" "$(systemctl show "$unit" -p ActiveState --value)"
done
printf 'ЮKassa: live; /webhook/ GET: %s\n' "$status"
