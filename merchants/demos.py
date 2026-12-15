"""What a demo may do, so that its visitors cannot use up what is free."""

from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone

from .models import Demo, DemoDay, Merchant

# Of all demos. Each may take 13 of the 1,000 messages a day of QStash.
PER_DAY = 50
DAY = timedelta(days=1)
LOCK = 7_301


class UsedUp(Exception):
    pass


def lock() -> None:
    """One demo at a time, until the transaction ends."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])


@transaction.atomic
def spend(merchant: Merchant) -> None:
    """Call it before locking any row of the merchant."""
    if not Demo.objects.filter(merchant=merchant).exists():
        return
    lock()
    demo = Demo.objects.get(merchant=merchant)
    today, _ = DemoDay.objects.get_or_create(day=timezone.now().date())
    if demo.over or not demo.left or today.used >= PER_DAY:
        raise UsedUp
    demo.used += 1
    demo.save(update_fields=["used"])
    today.used += 1
    today.save(update_fields=["used"])
