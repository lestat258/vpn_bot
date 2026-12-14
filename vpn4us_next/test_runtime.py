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
