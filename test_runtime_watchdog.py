import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from datetime import datetime, timezone
from runtime_watchdog import (cycle, PROFILES, service_state, backup_state,
                              maintenance_window, restart_events, GOOD, BAD, UNKNOWN, STALE)
from system_monitor import record_cycle, history, deliver


class WatchdogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','123')")
        self.units=PROFILES["test"][2]
        self.raw={u:{"LoadState":"loaded","ActiveState":"active","NRestarts":"0"} for u in self.units}
        self.sender=AsyncMock()
        self.busy=AsyncMock(return_value=False)

    def events(self):
        return history(self.path)["events"]

    def reader(self,u):
        return self.raw.get(u,{})

    async def tick(self,t,heartbeat=True):
        if heartbeat:
            record_cycle(self.path,{},now=t)
        await cycle(self.path,"test",now=t,reader=self.reader,busy_probe=self.busy,sender=self.sender)

    async def test_service_incident_recovery_and_no_heartbeat_overwrite(self):
        self.raw[self.units[0]]["ActiveState"]="failed"
        for t in (100,160,220):
            await self.tick(t)
        self.assertEqual(self.events()[0]["kind"],"opened")
        self.assertEqual(self.sender.await_count,1)
        self.raw[self.units[0]]["ActiveState"]="active"
        for t in (280,340):
            await self.tick(t,heartbeat=False)
        self.assertEqual(self.events()[0]["kind"],"recovered")
        self.assertEqual(history(self.path)["heartbeat"],220)
        self.assertEqual(self.sender.await_count,2)

    async def test_watchdog_reminder_hourly(self):
        self.raw[self.units[0]]["ActiveState"]="failed"
        for t in range(100,4001,60):
            await self.tick(t)
        self.assertEqual([x["kind"] for x in self.events()],["reminder","opened"])
        self.assertEqual(self.sender.await_count,2)

    async def test_maintenance_bounded(self):
        self.raw[self.units[2]]["ActiveState"]="inactive"
        self.busy.return_value=True
        for t in range(100,701,60):
            await self.tick(t)
        self.assertEqual(self.events(),[])
        for t in (760,820):
            await self.tick(t)
        self.assertEqual([x["kind"] for x in self.events()],["opened"])
        self.assertNotIn("Цикл мониторинга",self.events()[0]["label"])

    async def test_stale_monitor_independent(self):
        record_cycle(self.path,{},now=100)
        for t in (300,360,420):
            await self.tick(t,heartbeat=False)
        self.assertEqual(self.events()[0]["label"],"Цикл мониторинга · test")
        self.assertEqual(history(self.path)["heartbeat"],100)

    async def test_unknown_does_not_recover(self):
        self.raw[self.units[0]]["ActiveState"]="failed"
        for t in (100,160,220):
            await self.tick(t)
        self.raw[self.units[0]]={}
        for t in (280,340,400):
            await self.tick(t)
        self.assertEqual([x["kind"] for x in self.events()],["opened"])

    async def test_restart_counts_and_dedup(self):
        await self.tick(100)
        self.raw[self.units[0]]["NRestarts"]="2"
        await self.tick(160)
        await self.tick(220)
        self.raw[self.units[0]]["NRestarts"]="0"
        await self.tick(280)
        self.raw[self.units[0]]["NRestarts"]="1"
        await self.tick(340)
        self.assertEqual([x["kind"] for x in self.events()],["restarted"])
        self.assertEqual(self.sender.await_count,1)
        await deliver(self.path,sender=self.sender)
        self.assertEqual(self.sender.await_count,1)

    def test_backup_age_result_and_missing_data(self):
        now=datetime(2026,12,10,tzinfo=timezone.utc).timestamp()
        u={"LoadState":"loaded","ActiveState":"inactive","Result":"success",
           "ExecMainStatus":"0","ExecMainExitTimestamp":"Wed 2026-12-09 00:00:10 UTC"}
        self.assertEqual(backup_state(u,now),GOOD)
        self.assertEqual(backup_state(u,now+3*3600),STALE)
        self.assertEqual(backup_state({**u,"Result":"exit-code"},now),BAD)
        self.assertEqual(backup_state({**u,"ExecMainExitTimestamp":"n/a"},now),UNKNOWN)
        self.assertEqual(backup_state({**u,"ActiveState":"activating"},now),UNKNOWN)
        self.assertEqual(service_state({}),UNKNOWN)
