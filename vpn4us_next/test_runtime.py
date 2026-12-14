import base64
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from vpn4us_next import registry as reg, panels, service, orders
from vpn4us_next.vault import Vault, read, write, now
from vpn4us_next.setup_profile import preview_new_setup


def config():
    return json.loads(Path(__file__).with_name("example.json").read_text())


def setup(profile, mapping, backend="lab"):
    slots = set(preview_new_setup(profile).secret_slots) - {"backup.encryption_key"}
    return reg.fresh(profile, mapping, {k: "synthetic-only" for k in slots}, backend)


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "external"
        self.dest.mkdir()
        self.key = self.root / "archive.key"
        write(self.key, b"k" * 32)
        self.v = Vault(self.root / "instance")
        self.v.initialize(setup(**config()))
        ctx = self.v.locked()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.v = ctx.__enter__()
        service.activate(self.v, self.dest, self.key)

    def issue(self):
        self.sid, url = reg.grant(self.v, "evt", 100, "month", 15001)
        self.token = url.split("/")[-1]
        self.row = self.v.data["rows"][self.sid]
        return self.row

    def replace(self, v, same=False):
        infra = deepcopy(v.data["profile"]["infrastructure"])
        for r in infra["routes"]:
            if same:
                r["inbound_id"] += 5
            else:
                r["panel_instance_id"] = "fresh"
        if not same:
            infra["panels"][0]["instance_id"] = "fresh"
        return reg.plan(v.data, infra, ["de", "nl"])

    def move(self, v, same=False):
        p = self.replace(v, same)
        reg.apply(v, p, p["hash"], {} if same else {"panel.fresh.api_token": "new"},
                  lambda d: panels.discover(d, v.home))

    def test_event_replay_and_conflict(self):
        self.issue()
        self.assertEqual(reg.grant(self.v, "evt", 100, "month", 15001), (self.sid, None))
        for args in [(101, 15001), (100, 15002)]:
            with self.assertRaises(ValueError):
                reg.grant(self.v, "evt", args[0], "month", args[1])
        self.assertEqual(len(self.v.data["ledger"]), 1)

    def test_bad_amount(self):
        with self.assertRaises(ValueError):
            reg.grant(self.v, "bad", 10, "month", 15000)

    def test_encrypted_state(self):
        self.issue()
        for value in (self.token, self.row["uid"], "synthetic-only"):
            self.assertNotIn(value.encode(), read(self.v.file))
        self.assertNotIn(self.token, json.dumps(self.v.data))

    def test_rotation_and_access(self):
        self.issue()
        self.assertEqual(panels.sync(self.v), [])
        with self.assertRaises(ValueError):
            reg.rotate(self.v, self.sid, 101)
        new = reg.rotate(self.v, self.sid, 100)
        with self.assertRaises(StopIteration):
            reg.resolve(self.v.data, self.token)
        self.assertEqual(len(reg.resolve(self.v.data, new.split("/")[-1])), 2)

    def test_inactive_and_stale(self):
        self.issue()
        panels.sync(self.v)
        for status in ("suspended", "revoked", "review", "archived"):
            self.row["status"] = status
            with self.assertRaises(ValueError):
                reg.resolve(self.v.data, self.token)
        self.row["status"] = "active"
        self.row["end"] = now()
        with self.assertRaises(ValueError):
            reg.resolve(self.v.data, self.token)

    def test_stale_plan(self):
        p = self.replace(self.v)
        self.issue()
        with self.assertRaisesRegex(ValueError, "STALE"):
            reg.apply(self.v, p, p["hash"], {}, None)

    def test_isolation(self):
        p = self.replace(self.v)
        with self.assertRaisesRegex(ValueError, "ISOLATION"):
            reg.apply(self.v, p, None, {}, None)

    def test_node_move_no_duplicate(self):
        self.issue()
        panels.sync(self.v)
        self.move(self.v, True)
        self.assertEqual(panels.sync(self.v), [])
        api = panels.adapters(self.v.data, self.v.home)["central-1"]
        self.assertEqual(len(api.inventory()), 1)
        self.assertEqual(api.inventory()[0]["inboundIds"], [105, 107])

    def test_new_panel_preserves_terms(self):
        self.issue()
        panels.sync(self.v)
        saved = deepcopy(self.row)
        self.move(self.v)
        self.assertEqual(panels.sync(self.v), [])
        row = self.v.data["rows"][self.sid]
        for k in ("uid", "digest", "subid", "end", "event", "ips"):
            self.assertEqual(row[k], saved[k])
        self.assertEqual(len(reg.resolve(self.v.data, self.token)), 2)

    def test_timeout_before_write(self):
        self.issue()
        with patch.object(panels.Lab, "change", side_effect=TimeoutError) as post:
            self.assertEqual(panels.sync(self.v), [self.sid])
            self.assertEqual(panels.sync(self.v), [self.sid])
            post.assert_called_once()
        with self.assertRaisesRegex(ValueError, "UNCERTAIN"):
            self.move(self.v)
        self.assertEqual(panels.sync(self.v), [self.sid])

    def test_lost_ack(self):
        self.issue()
        original = panels.Lab.change

        def lost(*a):
            original(*a)
            raise TimeoutError

        with patch.object(panels.Lab, "change", lost):
            self.assertEqual(panels.sync(self.v), [self.sid])
            self.assertEqual(panels.sync(self.v), [])
        self.assertEqual(len(self.v.data["operations"]), 1)

    def test_foreign_uuid(self):
        self.issue()
        api = panels.adapters(self.v.data, self.v.home)["central-1"]
        api.change("add", dict(email="foreign", id=self.row["uid"]), [100])
        self.assertEqual(panels.sync(self.v), [self.sid])
        self.assertEqual(len(api.inventory()), 1)

    def test_missing_known_client(self):
        self.issue()
        panels.sync(self.v)
        api = panels.adapters(self.v.data, self.v.home)["central-1"]
        api.path.unlink()
        self.assertEqual(panels.sync(self.v), [self.sid])
        self.assertFalse(api.path.exists())

    def test_independent_partial(self):
        d = self.v.data
        infra = d["profile"]["infrastructure"]
        d["profile"]["tariffs"][0]["ip_limit"] = 0
        infra["panels"].append(dict(instance_id="b", api_url="https://b.invalid"))
        infra["routes"][0]["panel_instance_id"] = "b"
        d["credentials"]["panel.b.api_token"] = "test"
        self.issue()
        apis = panels.adapters(d, self.v.home)
        with patch.object(apis["b"], "inventory", side_effect=TimeoutError):
            self.assertEqual(panels.sync(self.v, apis), [self.sid])
        self.assertEqual(len(reg.resolve(d, self.token)), 1)
        self.assertEqual(panels.sync(self.v), [])
        self.assertEqual(len(reg.resolve(d, self.token)), 2)

    def archive(self):
        return service.backup(self.v, self.dest, self.key, True)

    def test_backup_cadence(self):
        self.assertIsNone(service.backup(self.v, self.dest, self.key))
        self.v.data["last_backup"] = 0
        self.assertTrue(service.backup(self.v, self.dest, self.key).exists())

    def test_authentication(self):
        src = self.archive()
        wrong = self.root / "wrong"
        write(wrong, b"w" * 32)
        target = Vault(self.root / "restored")
        with self.assertRaises(InvalidTag):
            reg.restore(target, src, wrong)
        src.write_bytes(read(src)[:-1])
        with self.assertRaises(InvalidTag):
            reg.restore(target, src, self.key)
        self.assertFalse(target.home.exists())

    def test_no_overwrite(self):
        with self.assertRaises(FileExistsError):
            reg.restore(self.v, self.archive(), self.key)

    def test_recovery_without_source(self):
        self.issue()
        panels.sync(self.v)
        target = Vault(self.root / "recovered")
        reg.restore(target, self.archive(), self.key)
        with target.locked() as v:
            with self.assertRaises(ValueError):
                reg.resolve(v.data, self.token)
            with self.assertRaises(ValueError):
                reg.grant(v, "new", 100, "month", 15001)
            self.move(v)
            with self.assertRaisesRegex(ValueError, "RECONCILE"):
                service.activate(v, self.dest, self.key)
            service.activate(v, self.dest, self.key, service.reconciliation(v.data))
            self.assertEqual(len(reg.resolve(v.data, self.token)), 2)
            self.assertEqual(v.data["ledger"], self.v.data["ledger"])
            self.assertEqual(reg.grant(v, "evt", 100, "month", 15001), (self.sid, None))

    def test_remaining_quota(self):
        self.v.data["profile"]["tariffs"][0]["traffic_gb"] = 1
        self.issue()
        panels.sync(self.v)
        self.move(self.v)
        self.assertEqual(panels.sync(self.v), [self.sid])
        reg.confirm_usage(self.v, self.sid, 1000, "counter-1")
        self.assertEqual(panels.sync(self.v), [])
        api = panels.adapters(self.v.data, self.v.home)["fresh"]
        self.assertEqual(api.inventory()[0]["client"]["totalGB"], 2**30 - 1000)

    def test_payment_binding(self):
        d = self.v.data
        d["orders"]["o"] = dict(owner=100, payment="p", tariff="month", amount=15001)
        obj = dict(id="p", status="succeeded", paid=True, test=True, amount=orders.amount(15001),
                   recipient=dict(account_id="12345"), metadata=dict(instance=d["instance"], order="o"))
        for k, bad in dict(id="x", paid=False, test=False, amount=orders.amount(1),
                           metadata={}, refunded_amount=orders.amount(10)).items():
            with self.assertRaises(ValueError):
                orders.settle(self.v, "o", dict(obj, **{k: bad}))
        self.assertTrue(orders.settle(self.v, "o", obj))
        self.assertIsNone(orders.settle(self.v, "o", obj))

    def test_http(self):
        self.issue()
        panels.sync(self.v)
        other = Vault(self.root / "reader")
        other.initialize(self.v.data)
        app = service.application(other.home)
        for token, status in [(self.token, "200 OK"), ("x" * 43, "404 Not Found")]:
            result = []
            body = app(dict(PATH_INFO="/s/" + token, REQUEST_METHOD="GET"), lambda *x: result.extend(x))
            self.assertEqual(result[0], status)
            self.assertIn("no-store", dict(result[1])["Cache-Control"])
            if token == self.token:
                self.assertEqual(base64.b64decode(body[0]).count(b"vless://"), 2)

    def test_refuse_new_archive_key(self):
        new = self.root / "other.key"
        write(new, b"z" * 32)
        with self.assertRaisesRegex(ValueError, "ARCHIVE_KEY_CHANGED"):
            service.backup(self.v, self.dest, new, True)

    def test_refuse_insecure_key(self):
        self.key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "PRIVATE_FILE_REQUIRED"):
            self.archive()

    def test_recovery_no_early_panel_writes(self):
        self.issue()
        target = Vault(self.root / "copy")
        reg.restore(target, self.archive(), self.key)
        with target.locked() as v, patch.object(panels.Lab, "change") as change:
            with self.assertRaises(ValueError):
                panels.sync(v)
            change.assert_not_called()

    def test_finite_counter_regression(self):
        self.v.data["profile"]["tariffs"][0]["traffic_gb"] = 1
        self.issue()
        panels.sync(self.v)
        api = panels.adapters(self.v.data, self.v.home)["central-1"]
        initial = api.inventory()
        with patch.object(panels.Lab, "inventory", return_value=[dict(initial[0], usedTraffic=200)]):
            self.assertEqual(panels.sync(self.v), [])
        self.assertEqual(panels.sync(self.v), [self.sid])
        self.assertEqual(self.row["used"], 200)
        self.assertFalse(self.row["proof"])

    def test_edited_ledger_rejected(self):
        self.issue()
        self.v.data["ledger"]["evt"]["amount"] += 1
        with self.assertRaises(ValueError):
            self.archive()

    def test_expired_evidence(self):
        self.issue()
        panels.sync(self.v)
        with patch.object(reg, "now", return_value=now() + 300001):
            with self.assertRaises(ValueError):
                reg.resolve(self.v.data, self.token)

    def test_lab_no_network(self):
        with patch.object(panels, "HTTPSConnection", side_effect=AssertionError) as network:
            self.issue()
            orders.check_accounts(self.v.data)
            panels.discover(self.v.data, self.v.home)
            self.assertEqual(panels.sync(self.v), [])
            network.assert_not_called()

    def test_unknown_instance_marker(self):
        self.v.data["backend"] = "xui"
        self.issue()
        with patch.object(panels, "https", return_value={"success": True, "obj": [
                {"id": 100, "remark": "other"}]}) as request:
            self.assertEqual(panels.sync(self.v), [self.sid])
            request.assert_called_once()
            self.assertIsNone(request.call_args.args[-1])

    def test_xui_contract(self):
        self.v.data["backend"] = "xui"
        self.issue()
        clients, posts = [], []

        def exchange(url, path, auth, payload):
            self.assertTrue(auth.startswith("Bearer "))
            if path.endswith("nodes/list"):
                return dict(success=True, obj=[
                    dict(id=i, name=r + "-node-1", enable=True, status="online", lastHeartbeat=now() // 1000)
                    for i, r in [(100, "de"), (102, "nl")]])
            if path.endswith("inbounds/list"):
                return dict(success=True, obj=[
                    dict(id=i, nodeId=i, remark=f"vpn4us:central-1:{r}-node-1:{r}", port=443,
                         enable=True, disableFlow=False, protocol="vless",
                         settings=json.dumps(dict(clients=clients)),
                         streamSettings=json.dumps(dict(network="tcp", security="tls",
                                                   tlsSettings=dict(serverName=r + ".example.invalid"))))
                    for i, r in [(100, "de"), (102, "nl")]])
            if path.endswith("clients/add"):
                posts.append(payload)
                clients.append(payload["client"])
                return dict(success=True)
            self.assertIn("clients/get/", path)
            return dict(success=True, obj=dict(client=clients[0], inboundIds=[100, 102], usedTraffic=0))

        with patch.object(panels, "https", side_effect=exchange), patch.object(panels, "check_tls"):
            self.assertEqual(panels.sync(self.v), [])
            self.assertEqual(panels.sync(self.v), [])
            self.assertEqual(len(posts), 1)
            links = reg.resolve(self.v.data, self.token)
            self.assertEqual(len(links), 2)
            self.assertTrue(all(self.row["uid"] in x and "synthetic-only" not in x for x in links))

    def test_reconcile_lost_checkout(self):
        d = self.v.data
        d.update(backend="xui", phase="recovery")
        d["orders"]["o"] = dict(owner=100, tariff="month", amount=15001, state="creating")
        obj = dict(id="p", status="succeeded", paid=True, test=True, amount=orders.amount(15001),
                   recipient=dict(account_id="12345"), metadata=dict(instance=d["instance"], order="o"))
        with patch.object(orders, "check_accounts"), patch.object(orders, "provider", return_value=obj):
            orders.reconcile_order(self.v, "o", "p")
            with self.assertRaises(ValueError):
                orders.reconcile_order(self.v, "o", "p")
        self.assertEqual(d["phase"], "recovery")
        self.assertEqual(len(d["ledger"]), 1)
        reg.validate(d)

    def test_chat_isolation(self):
        self.v.data["backend"] = "xui"
        updates = [dict(update_id=1, message={"from": {"id": 777}, "text": "/start",
                                               "chat": {"type": "group", "id": 777}}),
                   dict(update_id=2, message={"from": {"id": 777}, "text": "/start",
                                               "chat": {"type": "private", "id": 777}})]
        with patch.object(orders, "telegram", side_effect=[updates, None, updates]) as api:
            orders.poll(self.v)
            orders.poll(self.v)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args_list[1].kwargs["chat_id"], 777)
        self.assertEqual(self.v.data["offset"], 3)

    def test_admin_private_status(self):
        self.v.data["backend"] = "xui"
        self.assertIn("Подписок", orders.command(self.v, 123456, "/status", 1))
        self.assertNotIn("Подписок", orders.command(self.v, 222, "/status", 2))

    def test_actual_setup_wizard(self):
        from vpn4us_next.__main__ import wizard
        answers = ["Sample", "https://a.invalid", "https://s.invalid", "777", "", "", "p1",
                   "https://panel.invalid", "", "route", "12", "", "", "trial", "Trial",
                   "", "", "", "", "route", ""]
        with patch("builtins.input", side_effect=answers):
            d = setup(**wizard())
        self.assertEqual(d["mapping"], {"trial": ["route"]})
        self.assertEqual(d["phase"], "setup")

    def test_live_profile_cannot_start(self):
        draft = config()
        draft["profile"]["service"]["environment"] = "live"
        with self.assertRaisesRegex(ValueError, "TEST_ONLY"):
            setup(**draft)

    def test_hold_after_unsettled_payment(self):
        self.v.data["orders"]["unknown"] = dict(owner=100, tariff="month", amount=15001, state="creating")
        target = Vault(self.root / "restored")
        reg.restore(target, self.archive(), self.key)
        with target.locked() as v:
            with self.assertRaisesRegex(ValueError, "UNSETTLED_ORDER"):
                service.activate(v, self.dest, self.key, service.reconciliation(v.data))
            self.assertEqual(v.data["phase"], "recovery")

    def test_same_inbound_new_node(self):
        self.issue()
        panels.sync(self.v)
        infra = deepcopy(self.v.data["profile"]["infrastructure"])
        infra["routes"][0]["node_instance_id"] = "new-node"
        proposal = reg.plan(self.v.data, infra, ["de"])
        reg.apply(self.v, proposal, proposal["hash"], {}, lambda d: panels.discover(d, self.v.home))
        self.assertEqual(len(reg.resolve(self.v.data, self.token)), 1)
        with patch.object(panels.Lab, "change") as change:
            self.assertEqual(panels.sync(self.v), [])
            change.assert_not_called()
        self.assertEqual(len(reg.resolve(self.v.data, self.token)), 2)

    def test_native_panel_objects(self):
        r = dict(id=1, protocol="vless", enable=True, disableFlow=False, port=19854,
                 remark="vpn4us:lab2:-:alpha", settings=dict(clients=[]),
                 streamSettings=dict(network="tcp", security="tls", tlsSettings=dict(serverName="127.0.0.1")))
        api = panels.XUI("https://127.0.0.1:19852/lab2", "test", "lab2",
                         [reg.Placement("alpha", "lab2", 1)])
        with patch.object(api, "request", return_value=[r]), patch.object(panels, "check_tls"):
            self.assertEqual(api.inventory(), [])
            r["settings"] = {"clients": {}}
            with self.assertRaises(ValueError):
                api.inventory()

    def test_invalid_panel_objects(self):
        for value in (None, 42, False, [], "null", "[]", "false", "{"):
            with self.assertRaises(ValueError):
                panels.panel_object(value)

    def test_numeric_global_client_id_is_not_uuid(self):
        expected = dict(id="synthetic", email="test")
        panels.verify_client(dict(id=23, uuid="synthetic", email="test"), expected)
        for obj in [dict(id=23), dict(id=True, uuid="synthetic"), dict(id=0, uuid="synthetic"),
                    dict(id="different", uuid="synthetic"), dict(id=23, uuid="other")]:
            with self.assertRaises(ValueError):
                panels.verify_client(dict(obj, email="test"), expected)

    def local_config(self):
        raw = config()["profile"]
        raw["payments"] = dict(provider="disabled")
        raw["tariffs"][0]["price_rub"] = "0"
        raw["service"].update(admin_origin="https://127.0.0.1:19852",
                              subscription_origin="https://127.0.0.1:19857")
        raw["infrastructure"] = dict(panels=[dict(instance_id="lab2", api_url="https://127.0.0.1:19852/lab2")],
                                     routes=[dict(route_id="a", panel_instance_id="lab2", inbound_id=1)])
        return raw

    def test_local_panel_only(self):
        raw = self.local_config()
        d = reg.fresh(raw, {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        with patch.object(orders, "telegram") as tg, patch.object(orders, "provider") as pay:
            orders.check_accounts(d)
            tg.assert_not_called()
            pay.assert_not_called()
        self.assertTrue(panels.adapters(d, self.v.home)["lab2"].local)
        reg.validate(d)

    def test_local_panel_rejects_nonlocal(self):
        for url in ("https://example.invalid", "https://127.0.0.1:443", "https://127.0.0.1.example:9082"):
            raw = self.local_config()
            raw["infrastructure"]["panels"][0]["api_url"] = url
            with self.assertRaisesRegex(ValueError, "LOOPBACK"):
                reg.fresh(raw, {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")

    def test_local_panel_rejects_payments(self):
        raw = self.local_config()
        raw["payments"] = dict(provider="yookassa", shop_id="123")
        with self.assertRaisesRegex(ValueError, "LOCAL_ONLY"):
            reg.fresh(raw, {"month": ["a"]}, {}, "xui-local")

    def test_local_panel_fails_before_connecting_to_external_route(self):
        raw = self.local_config()
        d = reg.fresh(raw, {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        api = panels.adapters(d, self.v.home)["lab2"]
        row = dict(id=1, protocol="vless", enable=True, disableFlow=False, port=19854,
                   remark="vpn4us:lab2:-:a", settings=dict(clients=[]), listen="0.0.0.0",
                   streamSettings=dict(network="tcp", security="tls", tlsSettings=dict(serverName="test.invalid")))
        with patch.object(api, "request", return_value=[row]), patch.object(panels, "check_tls") as tls:
            with self.assertRaisesRegex(ValueError, "LOCAL_ROUTE"):
                api.inventory()
            tls.assert_not_called()

    def test_local_service_needs_tls_and_configured_port(self):
        raw = self.local_config()
        d = reg.fresh(raw, {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        vault = Vault(self.root / "example")
        vault.initialize(d)
        for args in [(19857,), (19857, "cert"), (19858, "cert", "key")]:
            with self.assertRaises(ValueError):
                service.serve(vault.home, *args)

    def test_test_bot_guards_and_recovery(self):
        raw = self.local_config()
        self.v.data = reg.fresh(raw, {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        self.v.data["phase"] = "active"
        self.v.commit()
        bot = dict(is_bot=True, id=123, username="ExampleLocalBot")
        admin = dict(type="private", id=555)
        with patch.object(orders, "telegram") as api:
            for name in ("vpn258_bot", "lestat258_bot"):
                with self.assertRaises(ValueError):
                    orders.pair_local(self.v, 555, name, "123:synthetic")
            api.assert_not_called()
            for replies in [[bot, dict(url="busy")], [bot, dict(url=""), dict(type="group", id=555)],
                            [dict(bot, username="OtherBot")]]:
                api.side_effect = replies
                with self.assertRaises(ValueError):
                    orders.pair_local(self.v, 555, bot["username"], "123:synthetic")
                self.assertFalse(orders.bot_enabled(self.v.data))
            api.side_effect = [bot, dict(url=""), admin]
            orders.pair_local(self.v, 555, bot["username"], "123:synthetic")
            self.assertTrue(orders.bot_enabled(self.v.data))
            with self.assertRaises(ValueError):
                orders.command(self.v, 556, "/buy month", 1)
            self.assertIn("Локальная", orders.command(self.v, 555, "/start", 2))
            with self.assertRaises(ValueError):
                orders.pair_local(self.v, 555, bot["username"], "123:synthetic")
            target = Vault(self.root / "restored")
            reg.restore(target, self.archive(), self.key)
            with target.locked() as restored:
                self.assertEqual(restored.data["phase"], "recovery")
                with self.assertRaises(ValueError):
                    orders.poll(restored)

    def test_pair_private_code(self):
        vault = Vault(self.root / "private")
        d = reg.fresh(self.local_config(), {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        d["phase"] = "active"
        vault.initialize(d)
        bot = dict(is_bot=True, id=123, username="ExampleLocalBot")
        admin = dict(type="private", id=555)
        msg = {"text": "/start abc", "from": {"id": 555, "is_bot": False}, "chat": admin}
        updates = [dict(update_id=i, message=m) for i, m in enumerate([
            dict(msg, text="/start wrong"), dict(msg, forward_origin={}),
            dict(msg, chat=dict(type="group", id=555)), dict(msg, chat=dict(type="private", id=777)), msg])]
        replies = [bot, dict(url=""), updates, bot, dict(url=""), admin]
        with patch.object(orders, "telegram", side_effect=replies) as api, patch.object(
                orders.secrets, "token_hex", return_value="abc"):
            orders.pair_private(vault, bot["username"], "123:synthetic", "standard", lambda _: None)
            self.assertNotIn("sendMessage", [call.args[1] for call in api.call_args_list])
        with vault.locked(False) as v:
            self.assertEqual(v.data["offset"], 5)
            self.assertEqual(v.data["profile"]["telegram"]["admin_id"], 555)
            self.assertEqual(v.data["local_telegram"], "standard")
            reg.validate(v.data)

    def test_local_telegram_network_selection(self):
        d = reg.fresh(self.local_config(), {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        d["phase"] = "active"
        token = "123:" + "x" * 24
        with patch.object(orders, "https", return_value=dict(ok=True, result={})) as api:
            for network, suffix in (("standard", "/getMe"), ("test", "/test/getMe")):
                candidate = orders._candidate(d, "ExampleLocalBot", token, network)
                orders.telegram(candidate, "getMe")
                self.assertEqual(api.call_args.args[1], "/bot" + token + suffix)
            candidate["local_telegram"] = "standard"
            candidate["backend"] = "xui"
            with self.assertRaises(ValueError):
                orders.telegram(candidate, "getMe")

    def menu_setup(self):
        d = reg.fresh(self.local_config(), {"month": ["a"]}, {"panel.lab2.api_token": "demo"}, "xui-local")
        d.update(phase="active", local_bot="samplebot", local_telegram="standard")
        d["credentials"]["telegram.bot_token"] = "123:synthetic"
        d["profile"]["telegram"]["admin_id"] = 777
        self.v.data = d
        self.v.commit()
        return d

    def menu_update(self, uid, action, actor=777, chat=777, bot=123):
        return {"update_id": uid, "callback_query": {"id": "test", "data": action,
                "from": {"id": actor, "is_bot": False},
                "message": {"message_id": 8, "chat": {"type": "private", "id": chat},
                            "from": {"id": bot}}}}

    def test_local_buttons(self):
        self.menu_setup()
        update = dict(update_id=22, message={"from": {"id": 777, "is_bot": False},
                      "chat": {"type": "private", "id": 777}, "text": "/start"})
        with patch.object(orders, "telegram") as api:
            orders.poll(self.v, [update])
            self.assertEqual(api.call_args.args[1], "sendMessage")
            self.assertIn("issue:month", str(api.call_args.kwargs["reply_markup"]))
            orders.poll(self.v, [self.menu_update(23,"health")])
            self.assertEqual(api.call_args.args[1], "editMessageText")
            self.assertIn("Резервная копия", api.call_args.kwargs["text"])

    def test_local_buttons_no_cross_chat(self):
        self.menu_setup()
        with patch.object(orders, "telegram") as api:
            orders.poll(self.v, [self.menu_update(1, "issue:month", actor=999),
                                 self.menu_update(2, "issue:month", chat=999),
                                 self.menu_update(3, "issue:month", bot=999)])
            api.assert_not_called()
            self.assertFalse(self.v.data["rows"])

    def test_local_double_click(self):
        d = self.menu_setup()
        with patch.object(orders, "telegram") as api, patch.object(panels, "sync") as sync:
            orders.poll(self.v, [self.menu_update(10, "issue:month"), self.menu_update(11, "issue:month")])
            self.assertEqual(len(d["rows"]), 1)
            self.assertEqual(len(d["ledger"]), 1)
            sync.assert_called_once()
            self.assertIn("уже выдавалась", api.call_args.kwargs["text"])
            self.assertNotIn("https://", api.call_args.kwargs["text"])
            self.assertNotIn("synthetic", str(api.call_args.kwargs))
            reg.validate(d)

    def test_local_stale_button(self):
        self.menu_setup()
        with patch.object(orders, "telegram") as api:
            orders.poll(self.v, [self.menu_update(11, "issue:missing")])
            self.assertFalse(self.v.data["ledger"])
            self.assertIn("Локальная", api.call_args.kwargs["text"])

    def test_local_recovery_disables_long_poll(self):
        d = self.menu_setup()
        d["phase"] = "recovery"
        with patch.object(orders, "telegram") as api, self.assertRaises(ValueError):
            orders.next_updates(d, 4)
        api.assert_not_called()
