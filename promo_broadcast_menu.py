"""Only current manual promos are offered for a public promo broadcast.

Achievement definitions and previously granted codes remain untouched.
"""
import sqlite3
from contextlib import closing

ELIGIBLE = """trigger_type='manual' AND is_active=1
    AND (valid_until IS NULL OR datetime(valid_until)>datetime('now'))"""


def available_promos(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT code, discount_percent, valid_until FROM promocodes WHERE "
                          +ELIGIBLE+" ORDER BY created_at DESC, code").fetchall()
