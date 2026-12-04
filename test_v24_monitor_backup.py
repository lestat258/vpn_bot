import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,AsyncMock
from system_monitor import sample
from secure_backup_job import backup_scope


class MonitorBackupTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_injected_cycle_feeds_monitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key,value)")
            probe=AsyncMock(return_value={"panels":[{"id":7,"name":"Panel","state":"API доступен",
                    "metrics":{"cpu":12,"memory":40,"disk":20},"linked_nodes":[]}],"truncated":False})
            with patch("system_monitor.probe_panels",AsyncMock()) as duplicate, \
                 patch("system_monitor.local_metrics",return_value={"percent":{"cpu":None,"memory":40,"disk":20}}):
                _,observations,keys=await sample(path,panel_probe=probe)
            probe.assert_awaited_once_with(path)
            duplicate.assert_not_awaited()
            self.assertEqual(observations["panel:7"][1],"API доступен")
            self.assertEqual(observations["node:7:cpu"][1],12)
            self.assertIn("panel:7",keys)

    def test_backup_labels_do_not_guess_deployment(self):
        self.assertEqual(backup_scope("/var/lib/vpn4us-test/data"),"TEST")
        self.assertEqual(backup_scope("/var/lib/vpn4us/data"),"PRODUCTION")
        self.assertEqual(backup_scope("/tmp/fixture"),"ЛОКАЛЬНЫЙ")
