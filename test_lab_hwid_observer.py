import json
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lab_hwid_observer as o
import lab_hwid_setup as s


def packet(**changes):
    row={"uri":"/vpn4us-lab-sub/synthetic-key","status":"404","active":"true",
         "max":"true","blocked":"-","unsupported":"-"}
    row.update(changes)
    return b"<190>Dec 14 13:15:01 "+o.TAG+json.dumps(row).encode()


class ObserverTests(unittest.TestCase):
    def test_exact_native_response(self):
        value=o.parse(packet())
        self.assertEqual(value[0],"synthetic-key")
        self.assertEqual(value[1]["x-hwid-max-devices-reached"],"true")
        for update in ({"status":"200"},{"status":"502, 404"},{"max":"-"},
                {"active":"false"},{"blocked":"true"},{"unsupported":"true"},
                {"uri":"/vpn4us-lab-sub/key/hwid-status"},{"uri":"/prod/key"},
                {"uri":"/vpn4us-lab-sub/key?x=1"},{"uri":"/vpn4us-lab-sub/%2fkey"},
                {"max":"true, true"},{"uri":"/vpn4us-lab-sub/"+"x"*251},
                {"extra":"secret"}):
            with self.subTest(update=update):
                self.assertIsNone(o.parse(packet(**update)))
        self.assertIsNone(o.parse(b"fake "+o.TAG+packet()))
        self.assertIsNone(o.parse(packet().replace(b'"status": "404"',b'"status":"404","status":"404"')))
        self.assertIsNone(o.parse(b"x"*2049))

    def test_peer_credentials_and_no_forged_event(self):
        uid=os.geteuid()
        anc=[(socket.SOL_SOCKET,socket.SCM_CREDENTIALS,o.CRED.pack(os.getpid(),uid,os.getgid()))]
        self.assertTrue(o.trusted(anc,0,uid))
        self.assertFalse(o.trusted(anc,0,uid+1))
        self.assertFalse(o.trusted([],0,uid))
        self.assertFalse(o.trusted(anc,socket.MSG_TRUNC,uid))
        with patch("lab_hwid_observer.assigned_server",return_value=9),patch("lab_hwid_observer.record_rejection",return_value=True) as record:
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
                self.assertEqual(o.parse(raw)[0],"synthetic-key")
                self.assertTrue(o.trusted(anc,flags,os.geteuid()))
                self.assertEqual(p.stat().st_mode&0o777,0o660)

    def test_assigned_panel_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"db"
            with sqlite3.connect(p) as db:
                db.execute("CREATE TABLE servers(id INTEGER,url TEXT,is_active INTEGER)")
                db.executemany("INSERT INTO servers VALUES(?,?,?)",[(1,"https://prod.invalid",1),(2,o.LAB_PANEL+"/",1),(3,o.LAB_PANEL,0)])
            self.assertEqual(o.assigned_server(p),2)
            with sqlite3.connect(p) as db:
                db.execute("UPDATE servers SET is_active=1 WHERE id=3")
            with self.assertRaises(ValueError):
                o.assigned_server(p)


class SetupTests(unittest.TestCase):
    def test_only_exact_test_location_changes(self):
        original="server {\n listen 8443 ssl;\n server_name bot-test.vpn4us.ru;\n"+s.OLD+"\n location / { proxy_pass http://127.0.0.1:18000; }\n}\n"
        updated=s.rewrite(original,True)
        self.assertIn(s.NEW,updated)
        self.assertEqual(s.rewrite(updated,False),original)
        self.assertEqual(updated.count("proxy_pass http://127.0.0.1:18296"),1)
        self.assertIn("access_log syslog:server=unix:",updated)
        for bad in (original.replace("18296","2096"),original.replace("bot-test","prod"),original+s.OLD):
            with self.assertRaises(ValueError):
                s.rewrite(bad,True)
        self.assertNotIn("$http_",s.MAP_TEXT)
        self.assertNotIn("$request_uri",s.MAP_TEXT)
