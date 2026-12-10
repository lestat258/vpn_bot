"""Offline regression for the generated VPN4US HTTPS vhost."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class HttpsUploadLimitTests(unittest.TestCase):
    def test_shell_syntax(self):
        for name in ("install.sh", "deploy/setup_https.sh"):
            subprocess.run(["bash", "-n", str(ROOT / name)], check=True)

    def test_installer_uses_https_template(self):
        self.assertIn('bash deploy/setup_https.sh --admin-only',
                      (ROOT / "install.sh").read_text())

    def test_upload_limit_is_scoped_to_admin(self):
        source = (ROOT / "deploy/setup_https.sh").read_text()
        admin = re.findall(r"location /\s*\{([^{}]*)\}", source)
        proxied = [block for block in admin
                   if "proxy_pass http://127.0.0.1:8000;" in block]
        self.assertEqual(len(proxied), 1)
        self.assertEqual(re.findall(r"client_max_body_size\s+([^;]+);",
                                    proxied[0]), ["6m"])
        self.assertEqual(source.count("client_max_body_size"), 1)
        webhook = re.findall(r"location = /webhook/\s*\{([^{}]*)\}", source)
        self.assertEqual(len(webhook), 1)
        self.assertIn("proxy_pass http://127.0.0.1:8081;", webhook[0])
        self.assertNotIn("client_max_body_size", webhook[0])


if __name__ == "__main__":
    unittest.main()
