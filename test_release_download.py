import base64
import json
import unittest
from unittest.mock import patch

from release_bundle import pack, unpack, MAX_BUNDLE
from release_download import stage, fetch_bundle
from release_control import Controller
import test_release_engine as fixtures

BASE=fixtures.BASE
TARGET=fixtures.TARGET


class DownloadTests(unittest.TestCase):
    setUp=fixtures.EngineTests.setUp

    def controller(self):
        (self.state/"packages").mkdir(mode=0o700)
        return Controller(self.engine)

    def test_roundtrip_and_atomic_approval_without_service_restart(self):
        c=self.controller()
        raw=pack(self.package)
        self.assertEqual(stage(c,TARGET,raw),"staged")
        self.assertEqual(c.candidate(),TARGET)
        self.assertTrue(c.status()["installable"])
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")
        self.assertEqual(self.services.events,[])
        self.assertEqual(stage(c,TARGET,raw),"staged")
        self.assertEqual(len(list((self.state/"packages").iterdir())),1)

    def test_verified_legacy_mode_repaired_without_install(self):
        import os
        import stat
        c=self.controller()
        raw=pack(self.package)
        for old,new in ((0o664,0o644),(0o775,0o755)):
            self.source.chmod(old)
            fd=os.open(self.source,os.O_WRONLY)
            try:
                self.assertEqual(stage(c,TARGET,raw),"staged")
                self.assertEqual(stat.S_IMODE(self.source.stat().st_mode),new)
                # A previously opened writable handle no longer points at
                # the active application source.
                os.write(fd,b"untrusted")
                self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")
            finally:
                os.close(fd)
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.services.events,[])
        self.assertTrue(c.status()["installable"])

    def test_drift_or_unsafe_metadata_never_repaired(self):
        import os
        import stat
        c=self.controller()
        raw=pack(self.package)
        self.source.chmod(0o664)
        self.source.write_bytes(b"VERSION = 99\n")
        with self.assertRaises(ValueError):
            stage(c,TARGET,raw)
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode),0o664)
        self.source.write_bytes(b"VERSION = 1\n")
        for mode in (0o666,0o4664):
            self.source.chmod(mode)
            with self.assertRaises(ValueError):
                stage(c,TARGET,raw)
            self.assertEqual(stat.S_IMODE(self.source.stat().st_mode),mode)
        self.source.chmod(0o664)
        os.link(self.source,self.source.with_name("another.py"))
        with self.assertRaises(ValueError):
            stage(c,TARGET,raw)
        self.assertIsNone(c.candidate())

    def test_untrusted_directory_and_symlink_refused(self):
        c=self.controller()
        raw=pack(self.package)
        self.app.chmod(0o775)
        try:
            with self.assertRaisesRegex(ValueError,"Untrusted directory"):
                stage(c,TARGET,raw)
        finally:
            self.app.chmod(0o700)
        self.source.rename(self.app/"original.py")
        self.source.symlink_to(self.app/"original.py")
        with self.assertRaises(ValueError):
            stage(c,TARGET,raw)
        self.assertIsNone(c.candidate())

    def test_tampered_signature_leaves_previous_approval(self):
        c=self.controller()
        previous="c"*40
        c.approved.write_text(previous+"\n")
        bundle=json.loads(pack(self.package))
        bundle["signature"]=base64.b64encode(b"x"*64).decode()
        self.source.chmod(0o664)
        with self.assertRaises(ValueError):
            stage(c,TARGET,json.dumps(bundle).encode())
        self.assertEqual(c.candidate(),previous)
        self.assertFalse((self.state/"packages"/TARGET).exists())
        self.assertEqual(self.source.stat().st_mode & 0o777,0o664)
        self.assertEqual(self.services.events,[])

    def test_wrong_remote_revision_and_source_drift(self):
        c=self.controller()
        raw=pack(self.package)
        with self.assertRaises(ValueError):
            stage(c,"c"*40,raw)
        self.source.write_bytes(b"VERSION = 99\n")
        with self.assertRaises(ValueError):
            stage(c,TARGET,raw)
        self.assertIsNone(c.candidate())
        self.assertEqual(self.services.events,[])

    def test_recovery_refuses_staging(self):
        c=self.controller()
        c.save_result("install",TARGET,"accepted")
        with self.assertRaises(ValueError):
            stage(c,TARGET,pack(self.package))
        self.assertIsNone(c.candidate())

    def test_invalid_payload_extra_traversal_and_size(self):
        c=self.controller()
        data=json.loads(pack(self.package))
        data["payload"]["../evil.py"]=base64.b64encode(b"bad").decode()
        with self.assertRaises(ValueError):
            stage(c,TARGET,json.dumps(data).encode())
        with self.assertRaises(ValueError):
            stage(c,TARGET,b"x"*(MAX_BUNDLE+1))
        self.assertIsNone(c.candidate())

    def test_wrong_channel_and_bad_remote_revision(self):
        c=self.controller()
        self.engine.channel="stable"
        with self.assertRaises(ValueError):
            stage(c,TARGET,pack(self.package))
        self.assertIsNone(c.candidate())
        with self.assertRaises(ValueError):
            fetch_bundle(self.state,"other")

    def test_busy_control_lock_refuses_stage(self):
        from release_engine import locked
        c=self.controller()
        with locked(c.lock):
            with self.assertRaises(BlockingIOError):
                stage(c,TARGET,pack(self.package))
        self.assertIsNone(c.candidate())

    def test_fixed_branch_transport_and_bundle_size(self):
        raw=pack(self.package)
        rev="c"*40
        responses=[b"true\n",b"https://github.com/lestat258/vpn_bot\n",
                   (TARGET+"\trefs/heads/releases/test\n").encode(),
                   b"",rev.encode()+b"\n",b"blob\n",str(len(raw)).encode(),raw,
                   (TARGET+"\trefs/heads/releases/test\n").encode()]
        with patch("release_download.git",side_effect=responses) as git:
            self.assertEqual(fetch_bundle(self.state,"test"),(TARGET,raw))
            self.assertIn("+refs/heads/packages/test:refs/vpn4us/packages/test",git.call_args_list[3].args)
        responses[6]=str(MAX_BUNDLE+1).encode()
        with patch("release_download.git",side_effect=responses) as git:
            with self.assertRaises(ValueError):
                fetch_bundle(self.state,"test")
            self.assertEqual(git.call_count,7)
