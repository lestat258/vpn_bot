import hashlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location("permission_normalizer",Path(__file__).resolve().parents[1]/"deploy/normalize_source_permissions.py")
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

def oid(data):
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()

class PermissionNormalizerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app=Path(tmp.name)
        self.source=self.app/"utils"
        self.source.mkdir()
        self.source.chmod(0o775)
        self.file=self.source/"example.py"
        self.file.write_bytes(b"pass\n")
        self.file.chmod(0o664)
        self.entries={"utils/example.py":oid(b"pass\n")}
        self.kw={"owner":os.geteuid(),"group":os.getegid(),"exclusive":True}

    def test_exact_hash_dry_run_and_apply(self):
        self.assertEqual(len(module.normalize(self.app,self.entries,**self.kw)),2)
        self.assertEqual(self.file.stat().st_mode&0o777,0o664)
        module.normalize(self.app,self.entries,apply=True,**self.kw)
        self.assertEqual(self.file.stat().st_mode&0o777,0o644)
        self.assertEqual(self.source.stat().st_mode&0o777,0o755)
        self.assertEqual(self.file.read_bytes(),b"pass\n")

    def test_mismatch_refuses_all_modes(self):
        self.file.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            module.normalize(self.app,self.entries,apply=True,**self.kw)
        self.assertEqual(self.source.stat().st_mode&0o777,0o775)
        self.assertEqual(self.file.stat().st_mode&0o777,0o664)

    def test_world_write_and_symlink_refused(self):
        self.file.chmod(0o666)
        with self.assertRaises(ValueError):
            module.normalize(self.app,self.entries,apply=True,**self.kw)
        self.file.unlink()
        self.file.symlink_to("/etc/passwd")
        with self.assertRaises(OSError):
            module.normalize(self.app,self.entries,apply=True,**self.kw)

    def test_unknown_paths_never_allowed(self):
        for path in ("data.db","config.py",".env","venv/a.py","test_demo.py","utils/secret.py","../x.py","release_download.py"):
            self.assertFalse(module.allowed(path))
        self.assertTrue(module.allowed("templates/admin_focus_policy.html"))
