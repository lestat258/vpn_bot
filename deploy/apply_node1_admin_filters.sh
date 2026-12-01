#!/usr/bin/env bash
# Apply only the administration UI changes on the isolated node1 test install.
set -euo pipefail
umask 077

[[ $EUID == 0 && $(hostname -s) == node1 && $# == 1 ]]
rev=$1
[[ $rev =~ ^[a-f0-9]{40}$ ]]
app=/opt/vpn4us-test
base=223b8067234bc19f903b334485359c656a19e684
files=(admin_list_filters.py admin_user_list.py admin_modules/users.py admin_modules/payments.py
       handlers/admin.py keyboards/keyboards.py payment_admin_view.py
       templates/users.html templates/user_detail.html templates/payments.html)
units=(vpn4us-test-admin.service vpn4us-test-bot.service)

for unit in "${units[@]}"; do
    [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$app" ]]
    systemctl is-active --quiet "$unit"
done
for file in "${files[@]}"; do
    [[ ! -L $app/$file ]]
    if git cat-file -e "$base:$file" 2>/dev/null; then
        if ! git show "$base:$file" | cmp -s - "$app/$file"; then
            printf 'Установка остановлена: %s отличается от исходной версии node1.\n' "$file" >&2
            exit 1
        fi
    elif [[ -e $app/$file ]]; then
        printf 'Установка остановлена: %s уже существует.\n' "$file" >&2
        exit 1
    fi
done

backup=$(mktemp -d /root/vpn4us-test-admin-filters.XXXXXXXX)
stage=$backup/stage
mkdir "$stage" "$backup/original"
git archive "$rev" "${files[@]}" | tar -x --no-same-owner -C "$stage"
for file in "${files[@]}"; do
    if [[ -f $app/$file ]]; then
        install -D -m 0600 "$app/$file" "$backup/original/$file"
    fi
done
"$app/venv/bin/python" - "$stage" <<'PY'
from pathlib import Path
import sys

from jinja2 import Environment

root = Path(sys.argv[1])
for path in root.rglob("*.py"):
    compile(path.read_text(), str(path), "exec")
for path in root.rglob("*.html"):
    Environment().parse(path.read_text())
PY

rollback() {
    status=$?
    trap - EXIT
    if (( status != 0 )); then
        printf 'Обновление не прошло. Восстанавливаю из %s.\n' "$backup" >&2
        systemctl stop "${units[@]}" || true
        for file in "${files[@]}"; do
            if [[ -f $backup/original/$file ]]; then
                install -m 0644 "$backup/original/$file" "$app/$file" || true
            else
                rm -f -- "$app/$file"
            fi
        done
        systemctl start "${units[@]}" || true
    fi
    exit "$status"
}
trap rollback EXIT
systemctl stop "${units[@]}"
for file in "${files[@]}"; do
    install -m 0644 "$stage/$file" "$app/$file"
done
systemctl start "${units[@]}"
ready=0
for attempt in {1..15}; do
    if curl --noproxy '*' -fs --max-time 2 http://127.0.0.1:18000/health >/dev/null &&
       systemctl is-active --quiet vpn4us-test-bot.service; then
        ready=1
        break
    fi
    sleep 1
done
(( ready ))
trap - EXIT
printf 'Фильтры установлены на node1. Копия исходников: %s\n' "$backup"
