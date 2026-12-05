"""Exercise the local control protocol using the real signed release engine."""
import shutil
import unittest
from unittest.mock import patch

from release_control import Controller, parse_request
from release_engine import locked
import test_release_engine as fixtures
from test_release_engine import BASE, TARGET


class ControlTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def prepare_controller(self):
        packages = self.state / "packages"
        packages.mkdir(mode=0o700)
        shutil.move(self.package, packages / TARGET)
        (self.state / "approved-revision").write_text(TARGET+"\n")
        return Controller(self.engine)

    def send(self, controller, raw):
        replies = []
        controller.handle(raw, replies.append)
        self.assertEqual(len(replies), 1)
        return replies[0]

    def test_exact_protocol(self):
        self.assertEqual(parse_request(b"STATUS\n"), ("status", None))
        self.assertEqual(parse_request(b"REFRESH\n"), ("refresh", None))
        self.assertEqual(parse_request(("INSTALL "+TARGET+"\n").encode()), ("install",TARGET))
        for value in (b"INSTALL /tmp/file\n", b"INSTALL main\n", b"STATUS\nextra",
                      b"ROLLBACK\n", b"REFRESH other.service\n", b"REFRESH\nextra", b"EXEC reboot\n", b"INSTALL "+b"a"*41+b"\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_request(value)

    def test_install_status_rollback_and_replay(self):
        c = self.prepare_controller()
        status = self.send(c,b"STATUS\n")
        self.assertTrue(status["installable"])
        self.assertFalse(status["rollbackable"])
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"accepted")
        status = self.send(c,b"STATUS\n")
        self.assertEqual(status["installed"],TARGET)
        self.assertFalse(status["installable"])
        self.assertTrue(status["rollbackable"])
        self.assertEqual(status["last"]["state"],"succeeded")
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"rejected")
        self.assertEqual(self.send(c,("ROLLBACK "+TARGET+"\n").encode())["state"],"accepted")
        self.assertEqual(self.engine.revision(),BASE)

    def test_no_approval_no_install(self):
        c = Controller(self.engine)
        self.assertFalse(self.send(c,b"STATUS\n")["installable"])
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"rejected")
        self.assertEqual(self.services.events,[])

    def test_wrong_revision_and_tampered_package_rejected(self):
        c = self.prepare_controller()
        self.assertEqual(self.send(c,("INSTALL "+BASE+"\n").encode())["state"],"rejected")
        (c.package(TARGET)/"payload/bot.py").write_bytes(b"tampered")
        self.assertFalse(self.send(c,b"STATUS\n")["installable"])
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"rejected")
        self.assertEqual(self.services.events,[])

    def test_disconnected_bot_does_not_cancel(self):
        c = self.prepare_controller()
        def disconnected(payload):
            raise BrokenPipeError()
        c.handle(("INSTALL "+TARGET+"\n").encode(),disconnected)
        self.assertEqual(self.engine.revision(),TARGET)
        self.assertEqual(c.last_result()["state"],"succeeded")

    def test_failure_after_acceptance_reported(self):
        c = self.prepare_controller()
        self.services.fail_health=1
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"accepted")
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(c.last_result()["state"],"failed")

    def test_interrupted_operation_never_replayed(self):
        c = self.prepare_controller()
        c.save_result("install",TARGET,"accepted")
        self.assertTrue(self.send(c,b"STATUS\n")["recovery_required"])
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"rejected")
        self.assertEqual(self.services.events,[])

    def test_parallel_requests_refused(self):
        c = self.prepare_controller()
        with locked(c.lock):
            self.assertEqual(self.send(c,b"STATUS\n")["state"],"busy")

    def test_writable_package_rejected(self):
        c = self.prepare_controller()
        (c.package(TARGET)/"payload/bot.py").chmod(0o666)
        self.assertFalse(self.send(c,b"STATUS\n")["installable"])
        self.assertEqual(self.send(c,("INSTALL "+TARGET+"\n").encode())["state"],"rejected")
        self.assertEqual(self.services.events,[])


    def test_refresh_fixed_service_no_install_and_rate_limit(self):
        c = self.prepare_controller()
        # Verify the installed STABLE adapter's fixed unit without changing the engine.
        with patch.object(c.engine,"channel","stable"), patch.object(c,"status",return_value={"recovery_required":False}), patch("subprocess.run") as run:
            self.assertEqual(self.send(c,b"REFRESH\n"),{"state":"refresh_requested"})
            self.assertEqual(run.call_args.args[0],["/usr/bin/systemctl","--no-block","start","vpn4us-release-download.service"])
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertEqual(self.send(c,b"REFRESH\n"),{"state":"busy"})
            self.assertEqual(run.call_count,1)
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.services.events,[])
        self.assertIsNone(c.last_result())

    def test_refresh_blocked_during_recovery_or_other_command(self):
        c = self.prepare_controller()
        c.save_result("install",TARGET,"accepted")
        with patch("subprocess.run") as run:
            self.assertEqual(self.send(c,b"REFRESH\n"),{"state":"rejected"})
            run.assert_not_called()
        with locked(c.lock):
            self.assertEqual(self.send(c,b"REFRESH\n"),{"state":"busy"})

    def test_refresh_failure_does_not_claim_success(self):
        import subprocess
        c = Controller(self.engine)
        with patch.object(c,"status",return_value={"recovery_required":False}), patch("subprocess.run",side_effect=subprocess.CalledProcessError(1,"systemctl")):
            self.assertEqual(self.send(c,b"REFRESH\n"),{"state":"rejected"})
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.services.events,[])
