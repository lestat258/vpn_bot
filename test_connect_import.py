import unittest
from urllib.parse import urlsplit, parse_qs
from connect_import import launch_url
from pathlib import Path

class ImportTests(unittest.TestCase):
    def test_fragment_preserves_exact_subscription(self):
        for device in ("ios","android"):
            link="https://example.invalid:2096/sub/a%2Fb?x=1&y=%2B"
            p=urlsplit(launch_url(link,device))
            self.assertEqual((p.scheme,p.netloc,p.path,p.query),("https","vpn4us.ru","/connect/",""))
            self.assertEqual(parse_qs(p.fragment),{"url":[link],"device":[device]})
    def test_invalid_inputs_fall_back(self):
        for link in (None,"","http://example.invalid/sub","https://user:pass@example.invalid/sub",
                     "https://example.invalid/sub#x","https://example.invalid/sub\\x",
                     "https://example.invalid/sub\n","https://","https://example.invalid:99999/sub",
                     "https://example.invalid/"+"x"*2000):
            self.assertIsNone(launch_url(link,"ios"))
        self.assertIsNone(launch_url("https://example.invalid/sub","windows"))
    def test_static_page_has_no_external_resources(self):
        page=Path("templates/connect_import.html").read_text()
        script=Path("static/connect_import.js").read_text()
        self.assertIn('content="no-referrer"',page)
        self.assertIn("connect-src 'none'",page)
        self.assertIn('"/connect/connect.js"',page)
        self.assertIn('"incy://import/" + raw',script)
        self.assertIn('"hiddify://import/" + raw',script)
        self.assertNotIn("fetch(",script)
        self.assertNotIn("localStorage.",script)
    def test_mobile_clients_are_present(self):
        page=Path("templates/connect_import.html").read_text()
        script=Path("static/connect_import.js").read_text()
        for name in ("incy","hiddify","happ","v2raytun","streisand","shadowrocket","v2rayng"):
            self.assertIn('id="'+name+'"',page)
            self.assertIn('getElementById("'+name+'")',script)
        self.assertIn("Установка в 1 клик",page)
        self.assertIn("Другие клиенты",page)
