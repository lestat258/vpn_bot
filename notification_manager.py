"""Shared single-attempt delivery, not a scheduler.

Expiry reminders, monitor events and payment notices keep their own durable
claims and workers. Historical notification records remain in the database.
"""
import asyncio


async def deliver_once(send, *, timeout, logger, label):
    """Call the sender once; cancellation propagates, uncertain sends are not retried."""
    try:
        await asyncio.wait_for(send(),timeout)
    except Exception as exc:
        logger.warning("%s not confirmed: %s",label,type(exc).__name__)
        return "unconfirmed"
    return "sent"


if __name__ == "__main__":
    raise SystemExit("Retired entry point: use the supervised VPN4US workers.")
