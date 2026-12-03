#!/usr/bin/env bash
# Publish the isolated test host on the existing Nginx without binding 443.
set -euo pipefail
umask 022

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && $(hostname -s) == node1 ]] || fail 'Запусти от root на node1.'
domain=bot-test.vpn4us.ru
expected_ipv4=${VPN4US_TEST_IPV4:-31.77.142.92}
url="https://$domain:8443"
site=/etc/nginx/sites-enabled/vpn4us-test-bot-test.conf
webroot=/var/lib/vpn4us-test/acme
name=vpn4us-test-bot-test
lineage=/etc/letsencrypt/live/$name

exec 9>/run/vpn4us-test-https.lock
flock -n 9 || fail 'Настройка HTTPS уже выполняется.'
acme_ip=$(getent ahostsv4 "$domain" | awk '{print $1}' | sort -u) ||
    fail "DNS для $domain пока не резолвится."
[[ $acme_ip == "$expected_ipv4" ]] ||
    fail "DNS $domain возвращает $acme_ip, ожидается $expected_ipv4."
systemctl is-active --quiet vpn4us-test-admin.service
curl --noproxy '*' -fs --max-time 4 -H "Host: $domain" http://127.0.0.1:18000/health >/dev/null
[[ ! -e $site && ! -L $site ]] || fail 'Конфигурация тестового хоста уже существует.'
listeners=$(ss -H -ltnp '( sport = :80 or sport = :8443 )')
while IFS= read -r line; do
    [[ -z $line || $line == *'"nginx"'* ]] ||
        fail 'Порт 80 или 8443 занят другой службой.'
done <<< "$listeners"
command -v nginx >/dev/null || fail 'На node1 не найден Nginx.'
command -v certbot >/dev/null || fail 'На node1 не найден Certbot.'
nginx -t -q
if nginx -T 2>/dev/null | awk -v domain="$domain" '
    { sub(/#.*/, "") }
    $1 == "server_name" {
        for(i=2;i<=NF;i++) { value=$i; sub(/;$/, "", value); if(value==domain) found=1 }
    } END { exit !found }
'; then
    fail 'Домен уже объявлен в конфигурации Nginx.'
fi
read -r -p 'Email для сертификата Let’s Encrypt: ' email </dev/tty
[[ $email =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || fail 'Укажи корректный email.'

cd /opt/vpn4us-test
runuser -u vpn4us-test -- /opt/vpn4us-test/venv/bin/python - <<'PY'
import admin_password
import getpass
import sqlite3

path = "file:/var/lib/vpn4us-test/data/data.db?mode=rw"
with sqlite3.connect(path, uri=True, timeout=10) as db:
    current = dict(db.execute("""
        SELECT key,value FROM settings WHERE key IN ('admin_password','first_login')
    """))
    if current.get("first_login") == "true":
        password = getpass.getpass("Новый пароль тестовой админки (от 12 символов): ")
        again = getpass.getpass("Повтори новый пароль: ")
        if len(password) < 12 or password != again or admin_password.verify(current["admin_password"],password):
            raise SystemExit("Пароли не совпадают или не подходят.")
        db.executemany("UPDATE settings SET value=? WHERE key=?",
                       ((admin_password.encode(password), "admin_password"), ("false", "first_login")))
print("Пароль для публичной админки готов.")
PY
systemctl restart vpn4us-test-admin.service
install -d -m 0755 "$webroot/.well-known/acme-challenge"

tmp=$(mktemp -d)
changed=0
completed=0
cleanup() {
    rc=$?
    trap - EXIT
    if (( changed && !completed )); then
        rm -f -- "$site"
        nginx -t -q && systemctl reload nginx || true
    fi
    rm -rf -- "$tmp"
    exit "$rc"
}
trap cleanup EXIT
cat > "$tmp/site" <<EOF
server {
    listen 80;
    server_name $domain;
    location ^~ /.well-known/acme-challenge/ {
        root $webroot;
        try_files \$uri =404;
    }
    location / { return 308 $url\$request_uri; }
}
EOF
changed=1
install -m 0644 "$tmp/site" "$site"
nginx -t -q
if systemctl is-active --quiet nginx; then
    systemctl reload nginx
else
    systemctl start nginx
fi
certbot certonly --webroot --webroot-path "$webroot" --cert-name "$name" \
    --domain "$domain" --email "$email" --agree-tos --non-interactive --keep-until-expiring \
    --deploy-hook 'nginx -t -q && systemctl reload nginx'
cat >> "$tmp/site" <<EOF

server {
    listen 8443 ssl;
    server_name $domain;
    ssl_certificate $lineage/fullchain.pem;
    ssl_certificate_key $lineage/privkey.pem;

    proxy_set_header Host \$host;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_set_header X-Forwarded-For \$remote_addr;

    location = /webhook/ { proxy_pass http://127.0.0.1:18081; }
    location / { proxy_pass http://127.0.0.1:18000; }
}
EOF
install -m 0644 "$tmp/site" "$site"
nginx -t -q
systemctl reload nginx
for i in {1..12}; do
    if curl --noproxy '*' --resolve "$domain:8443:127.0.0.1" -fs --max-time 5 \
        "$url/health" >/dev/null; then
        completed=1
        break
    fi
    sleep 1
done
(( completed )) || fail 'Админка через HTTPS не прошла проверку.'
systemctl enable --now certbot.timer
printf 'Админка: %s/\nURL уведомлений: %s/webhook/\n' "$url" "$url"
