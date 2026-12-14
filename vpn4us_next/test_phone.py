import base64
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit, parse_qs

from vpn4us_next import phone_trial as trial


class PhoneTrialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = (self.root, self.root, "192.0.2.1", "test.invalid", 19443, 19912, "203.0.113.1")

    def test_subscription_and_port_scope(self):
        url, uri = trial.configs(*self.args)
        cfg = (self.root / "nginx.conf").read_text()
        self.assertIn("listen 192.0.2.1:19443 ssl;", cfg)
        self.assertIn("allow 203.0.113.1;", cfg)
        self.assertIn("deny all;", cfg)
        self.assertIn("access_log off;", cfg)
        self.assertIn(urlsplit(url).path, cfg)
        query = parse_qs(urlsplit(uri).query)
        self.assertEqual(query["security"], ["tls"])
        self.assertIn(query["path"][0], cfg)
        self.assertEqual(base64.b64decode((self.root / "subscription").read_bytes()).decode(), uri)

    def test_separate_credential_per_run(self):
        a, b = trial.configs(*self.args)
        c, d = trial.configs(*self.args)
        self.assertNotEqual(a, c)
        self.assertNotEqual(urlsplit(b).username, urlsplit(d).username)

    def test_local_backend_default_deny(self):
        trial.configs(*self.args)
        data = json.loads((self.root / "trial.json").read_text())
        self.assertEqual(data["inbounds"][0]["listen"], "127.0.0.1")
        self.assertEqual(data["outbounds"][0]["protocol"], "blackhole")
        rules = data["routing"]["rules"]
        for ip in ("127.0.0.0/8", "169.254.0.0/16", "192.0.2.1/32", "::/0"):
            self.assertIn(ip, rules[0]["ip"])
        self.assertEqual(rules[1], dict(type="field", network="tcp,udp", port="53", outboundTag="resolver"))
        self.assertEqual(rules[2]["port"], "80,443")

    def test_lifetime_and_rule_cleanup(self):
        unit = trial.unit_text("trial", "192.0.2.2", "192.0.2.1", "2027-01-01T10:00:00", "/run/trial.py")
        self.assertIn("RuntimeMaxSec=3600", unit)
        self.assertIn("DynamicUser=yes", unit)
        self.assertIn("Restart=no", unit)
        rules = [s for s in unit.splitlines() if "/iptables" in s]
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0].split(" -A ")[1], rules[1].split(" -D ")[1])
        self.assertIn("--datestop 2027-01-01T10:00:00", rules[0])
        self.assertIn("-s 192.0.2.2/32 -d 192.0.2.1/32 --dport 19443", rules[0])

    def test_dns_repair_preserves_link(self):
        url, uri = trial.configs(*self.args)
        link = urlsplit(uri)
        identity = [link.username, parse_qs(link.query)["path"][0], urlsplit(url).path]
        self.assertEqual(trial.configs(*self.args, resume=identity), (url, uri))
        identity[1] = "/ws/bad;value"
        with self.assertRaises(ValueError):
            trial.configs(*self.args, resume=identity)

    def test_repair_rejects_non_trial_units(self):
        for name in ("x-ui", "nginx", "../vpn4us2-phone-1234567890", "vpn4us2-local-serve"):
            with self.assertRaises(SystemExit):
                trial.existing_trial(name, "192.0.2.1", "192.0.2.2", None)
