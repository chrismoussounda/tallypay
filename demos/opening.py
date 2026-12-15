"""A shop of their own for each visitor. Closed after a day, never deleted."""

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from merchants import demos, keys
from merchants.models import Demo, Merchant
from payments import service as payments
from payments.models import Payment, PaymentEvent
from provider.models import Kind
from reconciliation import matching
from reconciliation.models import StatementLine
from tasks import queue
from webhooks import service as webhooks
from webhooks.models import Endpoint

PER_ADDRESS = 3
PER_DAY = 50
PEOPLE = [
    ("owner", "Ange", User.Role.OWNER),
    ("proposer", "Prisca", User.Role.OPERATOR),
    ("approver", "Divin", User.Role.OPERATOR),
]
# Days ago, amount, reference, and whether the payer paid.
SAMPLE = [
    (27, 15_000, "CMD-1001", True),
    (25, 42_500, "CMD-1002", True),
    (22, 8_000, "CMD-1003", False),
    (21, 27_000, "CMD-1004", True),
    (18, 63_000, "CMD-1005", True),
    (15, 12_000, "CMD-1006", True),
    (13, 35_000, "CMD-1007", True),
    (10, 20_000, "CMD-1008", True),
    (8, 54_000, "CMD-1009", False),
    (6, 18_500, "CMD-1010", True),
    (4, 9_500, "CMD-1011", True),
    (2, 31_000, "CMD-1012", True),
    (1, 47_000, "CMD-1013", True),
]
OVERCHARGED = "CMD-1008"
TOO_MUCH = 500


class TooMany(Exception):
    """From this address, in the last hour."""


class Full(Exception):
    """No more demos today."""


def _hidden(address: str) -> str:
    key = settings.SECRET_KEY.encode()
    return hmac.new(key, b"demo:" + address.encode(), hashlib.sha256).hexdigest()


@transaction.atomic
def open_one(address: str) -> Demo:
    demos.lock()
    now, hidden = timezone.now(), _hidden(address)
    recent = Demo.objects.filter(created_at__gt=now - demos.DAY)
    asked = recent.filter(address=hidden, created_at__gt=now - timedelta(hours=1))
    if asked.count() >= PER_ADDRESS:
        raise TooMany
    if recent.count() >= PER_DAY:
        raise Full
    merchant = keys.create_merchant("Boutique Démo")
    for days, amount, reference, paid in SAMPLE:
        _sample(merchant, now - timedelta(days=days), amount, reference, paid)
    demo = Demo.objects.create(merchant=merchant, address=hidden)
    for what, name, role in PEOPLE:
        User.objects.create_user(
            f"{what}-{merchant.id.hex}@demo.invalid",
            None,
            name=name,
            role=role,
            merchant=None if role == User.Role.OPERATOR else merchant,
            demo=demo,
        )
    matching.run(merchant)
    # Last, so that the sample is not sent.
    path = reverse("demo-inbox", args=[merchant.id])
    Endpoint.objects.create(
        merchant=merchant, url=settings.PUBLIC_URL.rstrip("/") + path
    )
    queue.add("close_demo", merchant.id, Demo.LASTS)
    return demo


def _sample(
    merchant: Merchant, at: datetime, amount: int, reference: str, paid: bool
) -> None:
    """Without the operator's delays, nor what wakes the app.

    No operator holds them, so nothing is ever asked of one about them.
    """
    payment = Payment.objects.create(
        merchant=merchant,
        amount=amount,
        reference=reference,
        provider="",
        created_at=at,
    )
    payment.events.create(kind=PaymentEvent.Kind.CREATED, created_at=at)
    settled = at + timedelta(seconds=5)
    if not paid:
        payments.fail(payment.id, settled)
        return
    payments.succeed(payment.id, settled)
    more = TOO_MUCH if reference == OVERCHARGED else 0
    StatementLine.objects.create(
        reference=payment.id, kind=Kind.CHARGE, amount=amount + more, moved_at=settled
    )


@queue.handles("close_demo")
@transaction.atomic
def _close(merchant_id: uuid.UUID, attempt: int) -> None:
    demos.lock()
    demo = Demo.objects.get(merchant_id=merchant_id)
    if demo.closed_at:
        return
    demo.closed_at, demo.address = timezone.now(), ""
    demo.save(update_fields=["closed_at", "address"])
    User.objects.filter(demo=demo).update(is_active=False)
    demo.merchant.keys.filter(revoked_at=None).update(revoked_at=timezone.now())
    for endpoint in demo.merchant.endpoints.filter(removed_at=None):
        webhooks.remove_endpoint(endpoint)
