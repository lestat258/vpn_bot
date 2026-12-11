import os
import stat
import tempfile
import unittest
from pathlib import Path
from subscription_renewal import renewal_lock
from promo_first_purchase import owner_checkout_lock


class OperationLockTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"

    def test_renewal_lock_created_private(self):
        with renewal_lock(self.path,20):
            lock=self.path.with_name(".renew-20.lock")
            self.assertTrue(lock.is_file())
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode),0o600)
            self.assertEqual(lock.stat().st_uid,os.geteuid())

    def test_owned_old_lock_mode_repaired_without_replacement(self):
        lock=self.path.with_name(".renew-20.lock")
        lock.write_text("unchanged")
        lock.chmod(0o644)
        inode=lock.stat().st_ino
        with renewal_lock(self.path,20):
            self.assertEqual(lock.stat().st_ino,inode)
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode),0o600)
            self.assertEqual(lock.read_text(),"unchanged")

    def test_symlink_rejected_without_touching_target(self):
        target=self.path.with_name("protected")
        target.write_text("unchanged")
        target.chmod(0o644)
        self.path.with_name(".renew-20.lock").symlink_to(target)
        with self.assertRaises(OSError):
            with renewal_lock(self.path,20):
                self.fail("unexpected lock acquisition")
        self.assertEqual(target.read_text(),"unchanged")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode),0o644)

    def test_hardlink_rejected(self):
        target=self.path.with_name("protected")
        target.write_text("unchanged")
        os.link(target,self.path.with_name(".renew-20.lock"))
        with self.assertRaises(PermissionError):
            with renewal_lock(self.path,20):
                self.fail("unexpected lock acquisition")
        self.assertEqual(target.read_text(),"unchanged")

    def test_checkout_lock_uses_same_private_permissions(self):
        with owner_checkout_lock(self.path,42):
            lock=self.path.with_name(".paid-checkout-042.lock")
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode),0o600)
