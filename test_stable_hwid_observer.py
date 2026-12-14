import json
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stable_hwid_observer as o
import stable_hwid_setup as s


def packet(**changes):
    row={"uri":"/example-sub/synthetic-key","status":"404","active":"true",
         "max":"true","blocked":"-","unsupported":"-"}
    row.update(changes)
    return b"<190>Dec 14 13:15:01 "+o.TAG+json.dumps(row).encode()


class ObserverTests(unittest.TestCase):
    def test_exact_native_response(self):
        value=o.parse(packet(),'/example-sub/')
        self.assertEqual(value[0],"synthetic-key")
        self.assertEqual(value[1]["x-hwid-max-devices-reached"],"true")
        for update in ({"status":"200"},{"status":"502, 404"},{"max":"-"},
                {"active":"false"},{"blocked":"true"},{"unsupported":"true"},
                {"uri":"/example-sub/key/hwid-status"},{"uri":"/prod/key"},
                {"uri":"/example-sub/key?x=1"},{"uri":"/example-sub/%2fkey"},
                {"max":"true, true"},{"uri":"/example-sub/"+"x"*251},
                {"extra":"secret"}):
            with self.subTest(update=update):
                self.assertIsNone(o.parse(packet(**update),'/example-sub/'))
        self.assertIsNone(o.parse(b"fake "+o.TAG+packet(),'/example-sub/'))
        self.assertIsNone(o.parse(packet().replace(b'"status": "404"',b'"status":"404","status":"404"'),'/example-sub/'))
        self.assertIsNone(o.parse(b"x"*2049,'/example-sub/'))

    def test_peer_credentials_and_no_forged_event(self):
        uid=os.geteuid()
        anc=[(socket.SOL_SOCKET,socket.SCM_CREDENTIALS,o.CRED.pack(os.getpid(),uid,os.getgid()))]
        self.assertTrue(o.trusted(anc,0,uid))
        self.assertFalse(o.trusted(anc,0,uid+1))
        self.assertFalse(o.trusted([],0,uid))
        self.assertFalse(o.trusted(anc,socket.MSG_TRUNC,uid))
        with patch("stable_hwid_observer.assigned_server",return_value=(9,"/example-sub/")),patch("stable_hwid_observer.record_rejection",return_value=True) as record:
            self.assertEqual(o.process("db",packet(),anc,0,uid+1),"untrusted")
            self.assertEqual(o.process("db",packet(status="200"),anc,0,uid),"ignored")
            record.assert_not_called()
            self.assertEqual(o.process("db",packet(),anc,0,uid),"queued")
            self.assertEqual(record.call_args.args[:4],("db",9,"synthetic-key",404))

    def test_kernel_unix_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"events"
            with o.bind_socket(p,os.getegid()) as receiver,socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sender:
                sender.sendto(packet(),str(p))
                raw,anc,flags,_=receiver.recvmsg(o.MAX_PACKET,socket.CMSG_SPACE(o.CRED.size))
                self.assertEqual(o.parse(raw,"/example-sub/")[0],"synthetic-key")
                self.assertTrue(o.trusted(anc,flags,os.geteuid()))
                self.assertEqual(p.stat().st_mode&0o777,0o660)

    def test_assigned_panel_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"db"
            with sqlite3.connect(p) as db:
                db.execute("CREATE TABLE servers(id INTEGER,url TEXT,sub_url TEXT,is_active INTEGER)")
                db.executemany("INSERT INTO servers VALUES(?,?,?,?)",[(1,"https://panel2.vpn4us.ru/panel","https://panel2.vpn4us.ru:2096/example-sub/",1),(2,"https://other.invalid","https://other.invalid:2096/sub/",0)])
            self.assertEqual(o.assigned_server(p),(1,"/example-sub/"))
            with sqlite3.connect(p) as db:
                db.execute("UPDATE servers SET is_active=1 WHERE id=2")
            with self.assertRaises(ValueError):
                o.assigned_server(p)
            with sqlite3.connect(p) as db:
                db.execute("UPDATE servers SET is_active=0 WHERE id=2")
                db.execute("UPDATE servers SET url='https://other.invalid' WHERE id=1")
            with self.assertRaises(ValueError):
                o.assigned_server(p)


class SetupTests(unittest.TestCase):
    def test_only_exact_gateway_changes(self):
        from sub_gateway_setup import nginx_config
        original=nginx_config("/cert.pem","/key.pem")
        updated=s.rewrite(original,True,original)
        self.assertIn(s.NEW,updated)
        self.assertEqual(s.rewrite(updated,False,original),original)
        self.assertEqual(updated.count("proxy_pass https://127.0.0.1:18296"),1)
        self.assertIn("access_log syslog:server=unix:",updated)
        for bad in (original.replace("18296","2096"),original.replace("panel2","other"),original+s.OLD):
            with self.assertRaises(ValueError):
                s.rewrite(bad,True,original)
        self.assertNotIn("$http_",s.MAP_TEXT)
        self.assertNotIn("$request_uri",s.MAP_TEXT)

    def test_remove_preserves_baseline(self):
        from unittest.mock import Mock
        from sub_gateway_setup import nginx_config
        original=nginx_config("/cert.pem","/key.pem")
        installed=s.rewrite(original,True,original)
        with tempfile.TemporaryDirectory() as tmp:
            site=Path(tmp)/"site"
            mapping=Path(tmp)/"map"
            unit=Path(tmp)/"unit"
            for p,data in ((site,installed),(mapping,s.MAP_TEXT),(unit,s.UNIT_TEXT)):
                p.write_text(data)
            with patch.object(s,"SITE",site),patch.object(s,"MAP",mapping),patch.object(s,"UNIT",unit),patch.object(s,"verify_setup",return_value=original),patch.object(s,"secure_file",side_effect=lambda p:p.read_text()),patch.object(s,"backup"),patch.object(s,"run"),patch.object(s,"atomic",side_effect=lambda p,t,*a:p.write_text(t)):
                s.remove()
                self.assertEqual(site.read_text(),original)
                self.assertFalse(mapping.exists())
                self.assertFalse(unit.exists())
