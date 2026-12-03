"""Public price HTTP contract without importing the live app."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from fastapi.responses import JSONResponse
from test_renewal_checkout import load_functions
import sqlite3

class PublicPriceRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_response_and_exact_origin(self):
        value={"currency":"RUB","price_kopecks":15000,"duration_days":30,"as_of":"2026-12-03T00:00:00+00:00"}
        prices=SimpleNamespace(public_price=Mock(return_value=value))
        env=load_functions("admin_modules/tariffs.py",{"public_monthly_price"},
            dict(Request=object,JSONResponse=JSONResponse,asyncio=asyncio,prices=prices,DB_PATH="unused",sqlite3=sqlite3))
        route=env["public_monthly_price"]
        for origin,expected in [("https://vpn4us.ru","https://vpn4us.ru"),
                                ("https://www.vpn4us.ru","https://www.vpn4us.ru"),
                                ("https://evil.example",None),
                                ("https://vpn4us.ru.evil.example",None)]:
            response=await route(SimpleNamespace(headers={"origin":origin}))
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers.get("access-control-allow-origin"),expected)
            self.assertNotIn("access-control-allow-credentials",response.headers)
        prices.public_price.return_value=None
        response=await route(SimpleNamespace(headers={"origin":"https://vpn4us.ru"}))
        self.assertEqual(response.status_code,503)
        self.assertEqual(response.headers["cache-control"],"no-store")
