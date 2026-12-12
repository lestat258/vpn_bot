"""Acceptance tests for V42 monitoring with temporary data and loopback only."""
import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from route_canary import collect, request
from route_quality import record, report
from system_monitor import record_cycle, history

ENV = {"VPN4US_CANARY_URL": "https://example.invalid/health",
       "VPN4US_CANARY_ROUTES": '[{"name":"TEST","port":19081,"max_ms":500}]'}


class RouteAcceptance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data.db"
        with sqlite3.connect(self.path):
            pass

    async def cycle(self, now, reference, route, env=ENV):
        async def probe(url, port=None):
            return reference if port is None else route
        batch = await collect(env=env, probe=probe)
        record(self.path, batch, now=now)
        record_cycle(self.path, batch["observations"], now=now,
                     canary_keys=set(batch["observations"]))
        return history(self.path, now=now)

    async def test_incident_lifecycle_and_unknown_not_recovery(self):
        for now in (6000, 6060, 6120):
            state = await self.cycle(now, ("ok", 20), ("failed", None))
        self.assertEqual([x["kind"] for x in state["events"]], ["opened"])
        self.assertEqual(state["states"][0]["active"], 1)
        state = await self.cycle(6180, ("failed", None), ("failed", None))
        self.assertEqual(state["states"][0]["active"], 1)
        self.assertEqual(len(state["events"]), 1)
        state = await self.cycle(6240, ("ok", 20), ("ok", 100))
        self.assertEqual(state["states"][0]["active"], 1)
        state = await self.cycle(6300, ("ok", 20), ("ok", 100))
        self.assertEqual(state["states"][0]["active"], 0)
        self.assertEqual([x["kind"] for x in state["events"]], ["recovered", "opened"])
        period = report(self.path, now=6300)["routes"][0]["hour"]
        self.assertEqual((period["ok"], period["failed"], period["unknown"]), (2, 3, 1))
        self.assertEqual(period["success"], 40)

    async def test_disabled_active_route_removed_not_recovered(self):
        for now in (6000, 6060, 6120):
            state = await self.cycle(now, ("ok", 20), ("ok", 800))
        self.assertEqual(state["events"][0]["kind"], "opened")
        state = await self.cycle(6180, ("ok", 20), ("ok", 20), env={})
        self.assertEqual(state["states"], [])
        self.assertEqual(state["events"][0]["kind"], "removed")
        self.assertEqual(state["events"][0]["delivery"], "not_required")
        self.assertEqual(report(self.path, now=6180)["configuration"], "disabled")

    async def test_unknown_breaks_consecutive_failure_count(self):
        for now in (6000, 6060):
            await self.cycle(now, ("ok", 20), ("failed", None))
        await self.cycle(6120, ("failed", None), ("failed", None))
        state = await self.cycle(6180, ("ok", 20), ("failed", None))
        self.assertEqual(state["events"], [])
        self.assertEqual(state["states"][0]["active"], 0)

    async def test_real_curl_rejecting_local_socks(self):
        greetings = []
        async def reject(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readexactly(2), timeout=3)
                methods = await asyncio.wait_for(reader.readexactly(head[1]), timeout=3)
                greetings.append((head[0], methods))
                writer.write(bytes((5, 255)))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(reject, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            result = await request("https://example.invalid/health", port)
        self.assertEqual(result, ("failed", None))
        self.assertEqual(len(greetings), 1)
        self.assertEqual(greetings[0][0], 5)
