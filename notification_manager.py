"""Retired notification manager. Expiry reminders, monitor events and payment
notices are owned by their dedicated durable delivery workers.
Historical notification records remain in the database.
"""

if __name__ == "__main__":
    raise SystemExit("Retired entry point: use the supervised VPN4US workers.")
