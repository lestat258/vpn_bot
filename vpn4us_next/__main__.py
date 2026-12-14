"""Local administrator interface. No credentials in process arguments."""
import argparse
import hashlib
from getpass import getpass
import json
import os
from pathlib import Path
import secrets
import sys
import time

from vpn4us_next import registry, service, panels, orders
from vpn4us_next.setup_profile import preview_new_setup
from vpn4us_next.vault import Vault, read, require, write


def load(path):
    return json.loads(read(path, private=False))


def wizard():
    def ask(name, default=""):
        return input(name + (f" [{default}]" if default else "") + " > ").strip() or default

    def number(name, default=""):
        return int(ask(name, default))

    service_info = dict(name=ask("Название"), environment="test",
                        admin_origin=ask("HTTPS администратора"),
                        subscription_origin=ask("HTTPS подписок"))
    tg = dict(admin_id=number("Telegram ID администратора"))
    payments = {"provider": ask("Платежи (disabled/yookassa)", "disabled")}
    if payments["provider"] == "yookassa":
        payments["shop_id"] = ask("Тестовый shop ID")
    servers, routes, tariffs, mapping = [], [], [], {}
    for _ in range(number("Сколько панелей", "1")):
        pid = ask("ID установки панели")
        servers.append(dict(instance_id=pid, api_url=ask("HTTPS панели")))
        for _ in range(number("Сколько маршрутов на панели", "1")):
            routes.append(dict(route_id=ask("ID маршрута"), panel_instance_id=pid,
                               inbound_id=number("Inbound ID"), node_instance_id=ask("ID ноды или Enter") or None))
    for _ in range(number("Сколько тарифов", "1")):
        tid = ask("ID тарифа")
        tariffs.append(dict(tariff_id=tid, name=ask("Название тарифа"), price_rub=ask("Цена, ₽", "0"),
                            duration_days=number("Дней", "30"), traffic_gb=number("ГиБ", "0"),
                            ip_limit=number("IP", "0")))
        mapping[tid] = ask("ID маршрутов через пробел").split()
    return dict(profile=dict(mode="new", service=service_info, telegram=tg, payments=payments,
                tax=dict(provider="disabled"), infrastructure=dict(panels=servers, routes=routes),
                tariffs=tariffs, backup=dict(destination="external_encrypted",
                                             interval_hours=number("Интервал копий, ч", "24"))),
                mapping=mapping)


def credentials(slots, backend):
    if backend == "lab":
        return {k: "synthetic-" + secrets.token_hex(8) for k in slots}
    if backend == "xui-local":
        slots.discard("telegram.bot_token")
    if not slots:
        return {}
    require(sys.stdin.isatty())
    return {k: getpass(k + " > ") for k in sorted(slots)}


def parser():
    p = argparse.ArgumentParser(prog="vpn4us2")
    p.add_argument("--home", required=True, type=Path)
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("setup", "restore", "backup", "activate", "worker"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--key", required=True, type=Path)
        if name == "setup":
            cmd.add_argument("--config")
            cmd.add_argument("--backend", choices=["lab", "xui", "xui-local"], default="lab")
        elif name == "restore":
            cmd.add_argument("archive")
        else:
            cmd.add_argument("--destination", required=True, type=Path)
            if name == "activate":
                cmd.add_argument("--reconciled")
            if name == "worker":
                cmd.add_argument("--once", action="store_true")
    for name in ("status", "sync", "diagnose", "audit"):
        sub.add_parser(name)
    sub.add_parser("serve").add_argument("--port", type=int, default=9082)
    sub.choices["serve"].add_argument("--tls-cert")
    sub.choices["serve"].add_argument("--tls-key")
    sub.add_parser("apply").add_argument("proposal")
    sub.choices["apply"].add_argument("--isolated", required=True)
    cmd = sub.add_parser("plan")
    cmd.add_argument("infra")
    cmd.add_argument("routes", nargs="+")
    cmd = sub.add_parser("usage")
    cmd.add_argument("sid")
    cmd.add_argument("bytes", type=int)
    cmd.add_argument("reference")
    sub.add_parser("pair-test-bot").add_argument("--username")
    cmd = sub.add_parser("reconcile-order")
    cmd.add_argument("ref")
    cmd.add_argument("payment")
    sub.add_parser("inventory").add_argument("snapshot")
    cmd = sub.add_parser("simulate")
    cmd.add_argument("event")
    cmd.add_argument("owner", type=int)
    cmd.add_argument("tariff")
    cmd.add_argument("kopecks", type=int)
    cmd.add_argument("output", type=Path)
    return p


def run(a):
    vault = Vault(a.home)
    op = a.action
    if op == "inventory":
        from dataclasses import asdict
        from vpn4us_next.legacy_inventory import audit_snapshot
        from vpn4us_next.vault import now
        print(json.dumps(asdict(audit_snapshot(a.snapshot, now_ms=now())), indent=2))
        return
    if op == "setup":
        require(not a.home.exists() and not a.key.resolve().is_relative_to(a.home.resolve()))
        if not a.config and input("1 — новая установка, 2 — восстановление [1] > ").strip() == "2":
            return registry.restore(vault, input("Архив > "), a.key)
        config = load(a.config) if a.config else wizard()
        p = preview_new_setup(config["profile"])
        require(p.backup_destination == "external_encrypted" and p.environment == "test")
        slots = set(p.secret_slots) - {"backup.encryption_key"}
        d = registry.fresh(config["profile"], config["mapping"], credentials(slots, a.backend), a.backend)
        key = secrets.token_bytes(32)
        d["archive_key_id"] = hashlib.sha256(key).hexdigest()
        write(a.key, key)
        vault.initialize(d)
        return
    if op == "restore":
        return registry.restore(vault, a.archive, a.key)
    if op == "pair-test-bot":
        require(sys.stdin.isatty() and sys.stderr.isatty(), "PRIVATE_TERMINAL_REQUIRED")
        import warnings
        from getpass import GetPassWarning
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            username = (a.username or input("Username нового бота > ")).strip().lstrip("@")
            network = input("1 — обычный Telegram, 2 — Telegram Test > ").strip()
            require(network in ("1", "2"), "INVALID_NETWORK")
            token = getpass(f"Токен нового @{username} > ").strip()
        orders.pair_private(vault, username, token, "standard" if network == "1" else "test")
        print("TEST_BOT_PAIRED")
        return
    if op == "serve":
        return service.serve(a.home, a.port, a.tls_cert, a.tls_key)
    if op == "worker":
        maintenance = 0
        while True:
            delay = 20
            try:
                with vault.locked() as v:
                    require(v.data["phase"] == "active")
                    if time.monotonic() >= maintenance or not v.data["last_backup"]:
                        service.backup(v, a.destination, a.key)
                        held = panels.sync(v)
                        if held:
                            print("HOLD", len(held), file=sys.stderr)
                        maintenance = time.monotonic() + 20
                    snapshot = v.data
                    local_bot = snapshot["backend"] == "xui-local" and orders.bot_enabled(snapshot)
                    if orders.bot_enabled(snapshot) and not local_bot:
                        orders.poll(v)
                if local_bot:
                    updates = orders.next_updates(snapshot, 0 if a.once else 4)
                    if updates:
                        with vault.locked() as v:
                            require(v.data["instance"] == snapshot["instance"] and
                                    v.data.get("local_bot") == snapshot["local_bot"])
                            orders.poll(v, updates)
                    delay = 0.1
            except Exception:
                if a.once:
                    raise
                print("WORKER_CHECK_REQUIRED", file=sys.stderr)
            if a.once:
                return
            time.sleep(delay)
    with vault.locked() as v:
        d = v.data
        if op == "status":
            print(json.dumps(dict(phase=d["phase"], instance=d["instance"], backend=d["backend"],
                                  subscriptions=len(d["rows"]), last_backup=d["last_backup"],
                                  held=[s for s, r in d["rows"].items() if not r["quota_known"]
                                        or set(r["proof"]) != set(r["routes"])],
                                  uncertain=[x for x in d["operations"].values() if x["state"] != "verified"])))
        elif op == "audit":
            require(d["backend"] == "lab" or sys.stdout.isatty(), "PRIVATE_TERMINAL_REQUIRED")
            print(json.dumps(dict(snapshot=d["snapshot"], ledger=d["ledger"],
                                  orders=d["orders"], reconciliation=service.reconciliation(d)), indent=2))
        elif op == "diagnose":
            service.diagnose(v)
            print("PROFILE_ACCOUNTS_INVENTORY_OK", d["backend"])
        elif op == "backup":
            print(service.backup(v, a.destination, a.key, True))
        elif op == "activate":
            service.activate(v, a.destination, a.key, a.reconciled)
        elif op == "sync":
            held = panels.sync(v)
            print(json.dumps(dict(held=held)))
            require(not held, "HOLD")
        elif op == "reconcile-order":
            orders.reconcile_order(v, a.ref, a.payment)
        elif op == "simulate":
            require(d["backend"] == "lab" or (d["backend"] == "xui-local" and a.kopecks == 0))
            require(not a.output.exists())
            sid, url = registry.grant(v, a.event, a.owner, a.tariff, a.kopecks)
            if url:
                write(a.output, url.encode())
            print(sid)
        elif op == "usage":
            registry.confirm_usage(v, a.sid, a.bytes, a.reference)
        elif op == "plan":
            print(json.dumps(registry.plan(d, load(a.infra), a.routes), indent=2))
        elif op == "apply":
            proposal = load(a.proposal)
            p = preview_new_setup(dict(d["profile"], infrastructure=proposal["infrastructure"]))
            slots = set(p.secret_slots) - {"backup.encryption_key"} - d["credentials"].keys()
            registry.apply(v, proposal, a.isolated, credentials(slots, d["backend"]),
                           lambda candidate: panels.discover(candidate, v.home))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        run(parser().parse_args())
    except Exception as exc:
        import re
        code = str(exc) if type(exc) is ValueError and re.fullmatch("[A-Z_]{3,60}", str(exc)) else "CHECK_FAILED"
        sys.exit(code)
