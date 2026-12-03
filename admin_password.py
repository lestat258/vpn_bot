"""Web administrator password encoding using the application's pinned cryptography."""
import hmac
import os
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

PREFIX = "$argon2id$"


def encode(password):
    return Argon2id(salt=os.urandom(16), length=32, iterations=2, lanes=1,
                    memory_cost=19456).derive_phc_encoded(password.encode())


def verify(stored, password):
    if not stored or not isinstance(password, str):
        return False
    if not stored.startswith(PREFIX):
        return hmac.compare_digest(stored.encode(), password.encode())
    try:
        Argon2id.verify_phc_encoded(password.encode(), stored)
        return True
    except (ValueError, InvalidKey):
        return False


def migrate(db):
    row = db.execute("SELECT value FROM settings WHERE key='admin_password'").fetchone()
    if row and row[0] and not row[0].startswith(PREFIX):
        db.execute("UPDATE settings SET value=? WHERE key='admin_password'", (encode(row[0]),))
