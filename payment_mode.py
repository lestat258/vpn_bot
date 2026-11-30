"""Explicit deployment payment mode; live by default, test requires opt-in.

Changing modes is a deployment operation on a separate database and shop,
not a switch for a database containing live balances or active orders.
"""
import os
import re


def mode():
    value=os.environ.get("VPN4US_PAYMENT_MODE","live")
    if value not in ("live","test"):
        raise ValueError("Invalid payment mode")
    return value


def require_key(secret):
    if not isinstance(secret,str) or not re.fullmatch(mode()+r"_[A-Za-z0-9_-]+",secret):
        raise ValueError("Payment key does not match deployment mode")


def require_provider_mode(test):
    if test is not (mode()=="test"):
        raise ValueError("Provider payment mode mismatch")


def require_live_fiscal():
    if mode()!="live":
        raise ValueError("Real fiscal writes disabled in test deployment")
