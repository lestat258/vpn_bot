import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import sub_gateway_setup as g


class GatewaySetupTests(unittest.TestCase):
    def test_exact_origins(self):
        base="https://panel2.vpn4us.ru:2096/sub/"
        self.assertTrue(g.origin_matches(base,"/sub/",base=True))
        self.assertTrue(g.origin_matches(base+"abcd","/sub/"))
        for bad in (base+"abcd/extra",base+"abcd?x=1",base.replace("2096","18296")+"abcd",
                    base.replace("panel2.vpn4us.ru","evil.invalid")+"abcd",
                    base.replace("https://","http://")+"abcd"):
            self.assertFalse(g.origin_matches(bad,"/sub/"))
        self.assertFalse(g.valid_path("/sub/../"))
        self.assertEqual(g.target_settings("/sub/")["subURI"],base)

    def test_scoped_transaction_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"panel.db"
            with sqlite3.connect(p) as db:
                db.executescript("""CREATE TABLE settings(id INTEGER PRIMARY KEY,key TEXT,value TEXT);
                    INSERT INTO settings VALUES(1,'subPort','2096'),(2,'other','unchanged');
                    CREATE TABLE clients(id INTEGER, value TEXT);
                    INSERT INTO clients VALUES(1,'preserved');""")
            old={"subListen":None,"subPort":"2096","subURI":None}
            new=g.target_settings("/sub/")
            g.change_settings(old,new,db_path=p)
            with sqlite3.connect(p) as db:
                self.assertEqual(dict(db.execute("SELECT key,value FROM settings")),new|{"other":"unchanged"})
            wrong=old|{"subPort":"555"}
            with self.assertRaises(RuntimeError):
                g.change_settings(wrong,old,db_path=p)
            g.change_settings(new,old,db_path=p)
            with sqlite3.connect(p) as db:
                self.assertEqual(dict(db.execute("SELECT key,value FROM settings")),{"subPort":"2096","other":"unchanged"})
                self.assertEqual(db.execute("SELECT * FROM clients").fetchall(),[(1,"preserved")])

    def test_config_preserves_public_tls_and_does_not_log_credentials(self):
        s=g.nginx_config("/cert.pem","/key.pem")
        for text in ("listen 0.0.0.0:2096 ssl;","listen [::]:2096 ssl;",
                     "proxy_pass https://127.0.0.1:18296;",
                     "proxy_ssl_verify on;","proxy_set_header Host panel2.vpn4us.ru:2096;",
                     "proxy_set_header X-Forwarded-For $remote_addr;","access_log off;"):
            self.assertIn(text,s)

    def test_exclusive_config_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"gateway.conf"
            with patch.object(g,"CONF",p):
                g.install_conf("first")
                with self.assertRaises(FileExistsError):
                    g.install_conf("second")
                self.assertEqual(p.read_text(),"first")
                self.assertEqual(list(Path(tmp).iterdir()),[p])

    def test_upstream_must_be_loopback(self):
        for addr,wanted in (("127.0.0.1:18296",True),("0.0.0.0:18296",False),("*:18296",False)):
            with patch.object(g,"listener",return_value=f'LISTEN 0 4096 {addr} 0.0.0.0:* users:(("x-ui",pid=1,fd=10))'):
                self.assertEqual(g.local_listener_ok(),wanted)

    def test_failed_cutover_invokes_rollback(self):
        old={"subListen":None,"subPort":"2096","subURI":None}
        new=g.target_settings("/sub/")
        row=("/sub/","/cert","/key",old,new,"abcd",{"active":True})
        folder=Path("/root/backup")
        with patch.object(g,"preflight",return_value=row),patch.object(g,"backup",return_value=folder),patch.object(g,"install_conf"),patch.object(g,"run",side_effect=RuntimeError("test")),patch.object(g,"restore") as restore:
            self.assertEqual(g.apply(),1)
            restore.assert_called_once_with(folder)
