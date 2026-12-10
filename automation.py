"""Retired automation entry point. Expiry reminders and automatic renewals
are owned by expiry_reminders.py and auto_renewal_worker.py respectively.
Do not start a parallel scheduler.
"""

if __name__ == "__main__":
    raise SystemExit("Retired entry point: use the supervised VPN4US workers.")
