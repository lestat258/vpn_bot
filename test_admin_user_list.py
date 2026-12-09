import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs

from admin_user_list import load_users, user_list_query


class AdminUserListTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "data.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id INTEGER,
                                    username TEXT, first_name TEXT, created_at TEXT, is_blocked INTEGER);
                CREATE TABLE subscriptions (telegram_id INTEGER, is_active INTEGER, end_date TEXT);
                INSERT INTO users VALUES
                    (1,1001,'user_1','Александр','2026-10-03 08:00:00',0),
                    (2,1002,'other','Ольга','2026-11-03 08:00:00',0),
                    (3,1003,'blocked','Иван','2026-11-03 08:00:00',1);
                INSERT INTO subscriptions VALUES (1001,1,''), (1001,1,'2100-01-01'),
                    (1002,1,'2000-01-01'), (1003,1,'2100-01-01');
            """)

    def test_status_month_and_literal_search(self):
        self.assertEqual(load_users(self.db, "active")["count"], 1)
        self.assertEqual(load_users(self.db, "expired", month="2026-11")["count"], 1)
        self.assertEqual(load_users(self.db, "blocked")["count"], 1)
        self.assertEqual(load_users(self.db, query="АЛЕКСАНДР")["count"], 1)
        self.assertEqual(load_users(self.db, query="@user_1")["count"], 1)
        self.assertEqual(load_users(self.db, query="1001")["count"], 1)
        self.assertEqual(load_users(self.db, query="%")["count"], 0)

    def test_partial_telegram_id_is_literal_and_respects_other_filters(self):
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("INSERT INTO users VALUES (4,835903009,'Target','Пользователь','2026-11-03 08:00:00',0)")
            db.execute("INSERT INTO subscriptions VALUES (835903009,1,'2100-01-01')")
        for query in ("3009","8359","835903009"):
            self.assertEqual([r[1] for r in load_users(self.db,query=query)["users"]],[835903009])
        self.assertEqual(load_users(self.db,"active",month="2026-11",query="3009",all_rows=True)["count"],1)
        self.assertEqual(load_users(self.db,"blocked",query="3009")["count"],0)
        self.assertEqual(load_users(self.db,query="30_9")["count"],0)
        self.assertEqual(load_users(self.db,query="30%9")["count"],0)

    def test_pagination_reaches_every_user_with_same_timestamp(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO users VALUES (?,?,NULL,NULL,'2026-11-03 08:00:00',0)",
                           ((i, 1000 + i) for i in range(4, 135)))
        seen = []
        for page in range(1, 13):
            seen.extend(row[1] for row in load_users(self.db, page=page, page_size=12)["users"])
        self.assertEqual(len(seen), 134)
        self.assertEqual(set(seen), set(range(1001, 1135)))
        self.assertEqual(load_users(self.db, page=400, page_size=12)["page"], 12)

    def test_shared_card_and_block_compare_and_set(self):
        from admin_user_list import user_card,set_user_block
        with sqlite3.connect(self.db) as db:
            db.execute("ALTER TABLE users ADD COLUMN balance REAL DEFAULT 0")
        user,count=user_card(self.db,1001)
        self.assertEqual((user[1],user[5],count),(1001,0,2))
        self.assertTrue(set_user_block(self.db,1001,True,expected=False))
        with self.assertRaises(ValueError):
            set_user_block(self.db,1001,True,expected=False)
        self.assertEqual(user_card(self.db,1001)[0][5],1)
        self.assertFalse(set_user_block(self.db,1001,False,expected=True))
        self.assertEqual(user_card(self.db,1001)[0][5],0)
        self.assertIsNone(user_card(self.db,9999))
        with self.assertRaises(ValueError):
            set_user_block(self.db,9999,True,expected=False)
        self.assertEqual(user_card(self.db,1003)[0][5],1)

    def test_web_block_requires_csrf_and_expected_state(self):
        import ast
        root=Path(__file__).resolve().parent
        source=(root/"admin_modules/users.py").read_text()
        handler=next(n for n in ast.parse(source).body
                     if isinstance(n,ast.AsyncFunctionDef) and n.name=="toggle_block_user")
        code=ast.unparse(handler)
        self.assertIn("check_auth(request)",code)
        self.assertIn("removal_previews.check",code)
        self.assertIn("set_user_block",code)
        self.assertNotIn("UPDATE users",code)
        template=(root/"templates/users.html").read_text()
        self.assertIn('name="csrf" value="{{ block_csrf }}"',template)
        self.assertIn('name="expected"',template)

    def test_pager_encodes_query(self):
        params = parse_qs(user_list_query("active", "2026-11", "Иван & Анна", 2))
        self.assertEqual(params, {"status": ["active"], "month": ["2026-11"],
                                  "q": ["Иван & Анна"], "page": ["2"]})
