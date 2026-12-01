"""Wire the isolated node1 VPN4US instance to the loopback test panel."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

APP = "/opt/vpn4us-test"
PYTHON = APP + "/venv/bin/python"
PANEL = "http://127.0.0.1:18253/vpn4us-lab"
SUB_URL = "https://bot-test.vpn4us.ru:8443/vpn4us-lab-sub/"
SITE = Path("/etc/nginx/sites-enabled/vpn4us-test-bot-test.conf")
ANCHOR = "    location = /webhook/ { proxy_pass http://127.0.0.1:18081; }"
SUB_ROUTE = "    location ^~ /vpn4us-lab-sub/ { proxy_pass http://127.0.0.1:18296; }"


class SetupError(ValueError):
    pass


def run(command, **kwargs):
    return subprocess.run(command, check=True, text=True, **kwargs)


def atomic_site(content, mode):
    fd, name = tempfile.mkstemp(prefix=".vpn4us-test-", dir=SITE.parent)
    try:
        with os.fdopen(fd, "w") as output:
            os.fchmod(output.fileno(), mode)
            output.write(content)
        os.replace(name, SITE)
    finally:
        Path(name).unlink(missing_ok=True)


def publish_subscription_route():
    if SITE.is_symlink() or not SITE.is_file():
        raise SetupError("Тестовый виртуальный хост Nginx не найден.")
    old = SITE.read_text()
    if (old.count(ANCHOR) != 1 or "server_name bot-test.vpn4us.ru;" not in old
            or "proxy_pass http://127.0.0.1:18000;" not in old):
        raise SetupError("Конфигурация тестового Nginx отличается от ожидаемой.")
    if SUB_ROUTE in old:
        return
    mode = SITE.stat().st_mode & 0o777
    atomic_site(old.replace(ANCHOR, ANCHOR + "\n" + SUB_ROUTE, 1), mode)
    try:
        run(["nginx", "-t", "-q"])
        run(["systemctl", "reload", "nginx"])
    except BaseException:
        atomic_site(old, mode)
        subprocess.run(["systemctl", "reload", "nginx"], check=False)
        raise


def token_from_lab():
    state = "/var/lib/vpn4us-test-panel"
    panel_app = "/opt/vpn4us-test-panel"
    result = run([
        "systemd-run", "--quiet", "--wait", "--collect", "--pipe", "--uid=vpn4us-test-panel",
        "-p", "WorkingDirectory=" + panel_app, "-p", "PrivateNetwork=yes",
        "-p", "ProtectSystem=strict", "-p", "ReadWritePaths=" + state,
        "-p", "InaccessiblePaths=/etc/x-ui /usr/local/x-ui",
        "--setenv=XUI_DB_TYPE=sqlite", "--setenv=XUI_DB_FOLDER=" + state + "/db",
        "--setenv=XUI_LOG_FOLDER=" + state + "/log", "--setenv=XUI_BIN_FOLDER=" + panel_app + "/bin",
        "--setenv=XUI_ENABLE_FAIL2BAN=false", panel_app + "/x-ui", "setting",
        "-getApiToken", "-tokenName", "vpn4us-lab-bot", "-tokenScope", "admin",
    ], capture_output=True)
    matches = re.findall(r"^apiToken:\s*([^\s]+)\s*$", result.stdout, re.MULTILINE)
    if len(matches) != 1:
        raise SetupError("Отдельная панель не выдала токен API.")
    return matches[0]


def request(client, method, endpoint, **kwargs):
    response = client.request(method, PANEL + endpoint, **kwargs)
    if response.status_code != 200:
        raise SetupError(f"API тестовой панели: HTTP {response.status_code}, {endpoint}.")
    result = response.json()
    if not isinstance(result, dict) or result.get("success") is not True:
        raise SetupError(f"Тестовая панель отклонила {endpoint}.")
    return result.get("obj")


def ensure_inbound(client):
    port = 18444
    remark = "VPN4US lab local"
    endpoint = "/panel/api/inbounds/list"
    rows = request(client, "GET", endpoint)
    if not isinstance(rows, list):
        raise SetupError("Тестовая панель вернула неверный список inbound.")
    if not rows:
        if run(["ss", "-H", "-ltn", "( sport = :18444 )"], capture_output=True).stdout.strip():
            raise SetupError("Локальный порт 18444 уже занят.")
        request(client, "POST", "/panel/api/inbounds/add", json={
            "up": 0, "down": 0, "total": 0, "remark": remark, "enable": True,
            "expiryTime": 0, "listen": "127.0.0.1", "port": port, "protocol": "vless",
            "settings": json.dumps({"clients": [], "decryption": "none"}),
            "streamSettings": json.dumps({"network": "tcp", "security": "none",
                                          "tcpSettings": {"header": {"type": "none"}}}),
            "sniffing": json.dumps({"enabled": False, "destOverride": []}),
        })
        rows = request(client, "GET", endpoint)
    if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get("remark") != remark
            or rows[0].get("listen") != "127.0.0.1" or rows[0].get("port") != port
            or rows[0].get("protocol") != "vless" or rows[0].get("enable") is not True):
        raise SetupError("В тестовой панели найден неожиданный набор inbound.")
    return rows[0]["id"]


def write_test_config(token):
    import httpx

    from encryption import EncryptionManager
    from inbound_policy import save_policy
    from runtime_config import DB_PATH
    from subscription_links import validate_subscription_base

    if DB_PATH != "/var/lib/vpn4us-test/data/data.db" or os.getenv("VPN4US_PAYMENT_MODE") != "test":
        raise SetupError("Ожидается база изолированного VPN4US в режиме test.")
    subscription_url = validate_subscription_base(SUB_URL)
    with closing(sqlite3.connect(DB_PATH, timeout=15)) as db:
        servers = db.execute("SELECT id,url FROM servers").fetchall()
        if len(servers) > 1 or servers and servers[0][1] != PANEL:
            raise SetupError("В тестовом VPN4US уже настроена другая панель.")
        name = "Тест возврата"
        tariffs = db.execute("SELECT id FROM tariffs WHERE name=?", (name,)).fetchall()
        if len(tariffs) > 1:
            raise SetupError("Найдено несколько тарифов «Тест возврата».")
        with httpx.Client(headers={"Authorization": "Bearer " + token}, timeout=8,
                          follow_redirects=False, trust_env=False) as client:
            inbound = ensure_inbound(client)
        encrypted = EncryptionManager(DB_PATH).encrypt(token)
        with db:
            if servers:
                server_id = servers[0][0]
                db.execute("UPDATE servers SET api_token=?, sub_url=?, is_active=1 WHERE id=?",
                           (encrypted, subscription_url, server_id))
            else:
                server_id = db.execute("""
                    INSERT INTO servers (name,url,api_token,is_active,sub_url)
                    VALUES ('Изолированная 3x-ui',?,?,1,?)
                """, (PANEL, encrypted, subscription_url)).lastrowid
            if tariffs:
                db.execute("UPDATE tariffs SET price_rub=10,duration_days=3,is_active=1 WHERE id=?",
                           (tariffs[0][0],))
            else:
                db.execute("""
                    INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit,is_active)
                    VALUES (?,10,3,1,1,1)
                """, (name,))
        save_policy(DB_PATH, server_id, {"mode": "manual", "inbound_ids": [inbound], "minimum_count": 1})
    print(f"Тестовый inbound #{inbound}: 127.0.0.1:18444 · VLESS.")
    print("Тариф «Тест возврата»: 10 ₽ · 3 дня.")


def main():
    if sys.argv[1:] == ["--write"]:
        write_test_config(sys.stdin.read().strip())
        return
    if os.geteuid() != 0 or run(["hostname", "-s"], capture_output=True).stdout.strip() != "node1":
        raise SetupError("Команду нужно выполнить от root на node1.")
    for service, directory in (("vpn4us-test-panel.service", "/opt/vpn4us-test-panel"),
                               ("vpn4us-test-bot.service", APP)):
        result = run(["systemctl", "show", service, "-p", "WorkingDirectory", "--value"],
                     capture_output=True)
        if result.stdout.strip() != directory:
            raise SetupError("Служба не принадлежит тестовому контуру.")
        run(["systemctl", "is-active", "--quiet", service])
    token = token_from_lab()
    publish_subscription_route()
    run(["runuser", "-u", "vpn4us-test", "--", "env", "VPN4US_DATA_DIR=/var/lib/vpn4us-test/data",
         "VPN4US_PAYMENT_MODE=test", "PYTHONPATH=" + APP, PYTHON, str(Path(__file__).resolve()), "--write"],
        input=token)
    print("Тестовая панель подключена к VPN4US.")


if __name__ == "__main__":
    try:
        main()
    except SetupError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Настройка остановлена: {type(exc).__name__}.") from None
