"""Compares the provider's statement with our books."""

import logging
import uuid
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from ledger import books
from ledger.models import Account, Entry
from merchants.models import Merchant
from payments import service as payments
from payments.models import Payment
from provider import operators
from provider.backends import NoAnswer, Seen
from provider.models import Kind, Provider
from refunds import service as refunds
from refunds.models import Refund
from tasks.models import Task

from . import resolving
from .models import Discrepancy, StatementLine

log = logging.getLogger(__name__)

# A statement can be late, so what is not there yet is not missing yet.
STATEMENT_LAG = timedelta(hours=1)
# Longer than the app keeps on asking the provider.
STUCK_AFTER = timedelta(hours=8)
LOOKED_BACK = timedelta(days=7)
# Each lookup waits on the provider's answer, not on us.
LOOKUPS_AT_ONCE = 8


def run(demo: Merchant | None = None) -> int:
    """Returns how many discrepancies of shops wait for someone.

    Of a demo, only its own money is compared, and nothing is late.
    """
    started = timezone.now()
    only = resolving.references_of(demo) if demo else None
    unsure = _import(only)
    waiting = StatementLine.objects.filter(matched_at=None).order_by("moved_at", "id")
    if only is not None:
        waiting = waiting.filter(reference__in=only)
    for line_id in list(waiting.values_list("id", flat=True)):
        try:
            _match(line_id)
        except Exception:
            # Left for the next run, so that the others are still compared.
            log.exception("Statement line %s was not matched", line_id)
    if demo:
        _find_missing(started, unsure, demo)
    else:
        _find_missing(started - STATEMENT_LAG, unsure)
        _find_stuck()
        _reopen_returns_nobody_makes()
    waiting_for = resolving.of_shops()
    return waiting_for.exclude(status=Discrepancy.Status.RESOLVED).count()


def _import(only: Collection[uuid.UUID] | None) -> set[uuid.UUID]:
    """Returns what the provider was asked about but did not answer."""
    lines: list[StatementLine] = []
    unsure: set[uuid.UUID] = set()
    now = timezone.now()
    asked = _to_look_up(only)
    with ThreadPoolExecutor(max_workers=LOOKUPS_AT_ONCE) as pool:
        answers = list(pool.map(_look_up, asked))
    for (kind, reference, booked, _provider), seen in zip(asked, answers, strict=True):
        if seen is None:
            unsure.add(reference)
            continue
        if seen.done:
            amount = booked if seen.amount is None else seen.amount
            lines.append(
                StatementLine(
                    reference=reference, kind=kind, amount=amount, moved_at=now
                )
            )
        elif seen.done is False and kind == Kind.RETURN:
            resolving.settle_return(reference, False)
    StatementLine.objects.bulk_create(lines, ignore_conflicts=True)
    return unsure


def _look_up(asked: tuple[Kind, uuid.UUID, int, str]) -> Seen | None:
    kind, reference, _booked, provider = asked
    try:
        return operators.backend(provider).seen(kind, reference)
    except NoAnswer:
        return None


def _to_look_up(
    only: Collection[uuid.UUID] | None,
) -> list[tuple[Kind, uuid.UUID, int, str]]:
    now = timezone.now()
    asked = Q(created_at__gte=now - LOOKED_BACK) & (
        ~Q(status="pending") | Q(created_at__lt=now - STUCK_AFTER)
    )
    if only is not None:
        asked &= Q(id__in=only)
    listed = StatementLine.objects.values("reference")
    operated = Payment.objects.filter(provider__in=Provider.values)
    found = [
        (Kind.CHARGE, payment.id, payment.amount, payment.provider)
        for payment in operated.filter(asked).exclude(id__in=listed)
    ] + [
        (Kind.REFUND, refund.id, refund.amount, refund.payment.provider)
        for refund in Refund.objects.filter(asked, payment__in=operated)
        .exclude(id__in=listed)
        .select_related("payment")
    ]
    trying = Task.objects.filter(
        kind="return_money", subject=OuterRef("id"), done_at=None
    )
    returned = (
        Discrepancy.objects.filter(
            action=Discrepancy.Action.RETURN, reference__in=operated.values("id")
        )
        .filter(
            Q(status=Discrepancy.Status.RESOLVED, resolved_at__gte=now - LOOKED_BACK)
            | Q(status=Discrepancy.Status.RETURNING) & ~Exists(trying)
        )
        .exclude(id__in=listed)
    )
    if only is not None:
        returned = returned.filter(id__in=only)
    backs = list(returned)
    paid_by = dict(
        Payment.objects.filter(id__in=[back.reference for back in backs]).values_list(
            "id", "provider"
        )
    )
    return found + [
        (Kind.RETURN, back.id, back.amount, paid_by[back.reference]) for back in backs
    ]


@transaction.atomic
def _match(line_id: int) -> None:
    line = StatementLine.objects.select_for_update().get(id=line_id)
    if line.matched_at:
        return
    if line.kind == Kind.CHARGE:
        _match_payment(line)
    elif line.kind == Kind.REFUND:
        _match_refund(line)
    else:
        resolving.settle_return(line.reference, True)
    _close_those_explained(line)
    line.matched_at = timezone.now()
    line.save(update_fields=["matched_at"])


def _match_payment(line: StatementLine) -> None:
    payment = Payment.objects.filter(id=line.reference).first()
    if payment is None:
        _report(Discrepancy.Kind.UNKNOWN, line, line.amount)
        return
    # The statement is the last word on what the provider never answered.
    try:
        payments.succeed(payment.id)
    except payments.AlreadySettled:
        found = _report(Discrepancy.Kind.AFTER_FAILURE, line, line.amount)
        resolving.give_back_by_policy(found)
        return
    if line.amount != payment.amount:
        _report(Discrepancy.Kind.WRONG_AMOUNT, line, line.amount - payment.amount)


def _match_refund(line: StatementLine) -> None:
    refund = Refund.objects.filter(id=line.reference).first()
    if refund is None:
        _report(Discrepancy.Kind.UNKNOWN, line, -line.amount)
        return
    try:
        refunds.succeed(refund.id)
    except refunds.AlreadySettled:
        _report(Discrepancy.Kind.AFTER_FAILURE, line, -line.amount)
        return
    if line.amount != refund.amount:
        _report(Discrepancy.Kind.WRONG_AMOUNT, line, refund.amount - line.amount)


def _report(kind: Discrepancy.Kind, line: StatementLine, amount: int) -> Discrepancy:
    found = Discrepancy(
        kind=kind, reference=line.reference, operation=line.kind, amount=amount
    )
    found.booking = _to_suspense(found, amount)
    found.save()
    return found


def _to_suspense(found: Discrepancy, amount: int) -> Entry:
    return books.post(
        f"Unexplained {found.kind} {found.reference}",
        {
            books.system("provider", Account.Kind.ASSET): amount,
            books.system("suspense", Account.Kind.LIABILITY): -amount,
        },
    )


def _close_those_explained(line: StatementLine) -> None:
    """What was missing or stuck, and has now appeared."""
    for found in Discrepancy.objects.select_for_update().filter(
        kind__in=[Discrepancy.Kind.MISSING, Discrepancy.Kind.STUCK],
        reference=line.reference,
    ):
        if found.status != Discrepancy.Status.RESOLVED:
            resolving.close(found, Discrepancy.Action.MATCHED)
        elif found.resolution:
            # It was written off, so its money is in the books no more.
            _report(Discrepancy.Kind.LATE, line, -found.amount)


def _find_missing(
    before: datetime, unsure: Collection[uuid.UUID], demo: Merchant | None = None
) -> None:
    payments_of = {"merchant": demo} if demo else {}
    refunds_of = {"payment__merchant": demo} if demo else {}
    listed = StatementLine.objects.values("reference")
    for payment in (
        Payment.objects.filter(
            **payments_of,
            status=Payment.Status.SUCCEEDED,
            entry__created_at__lt=before,
        )
        .exclude(id__in=listed)
        .exclude(id__in=unsure)
    ):
        _notice(Discrepancy.Kind.MISSING, payment.id, Kind.CHARGE, -payment.amount)
    for refund in (
        Refund.objects.filter(
            **refunds_of, status=Refund.Status.SUCCEEDED, settled_at__lt=before
        )
        .exclude(id__in=listed)
        .exclude(id__in=unsure)
    ):
        _notice(Discrepancy.Kind.MISSING, refund.id, Kind.REFUND, refund.amount)
    if demo:
        return
    for returned in (
        Discrepancy.objects.filter(
            action=Discrepancy.Action.RETURN,
            status=Discrepancy.Status.RESOLVED,
            resolved_at__lt=before,
        )
        .exclude(id__in=listed)
        .exclude(id__in=unsure)
    ):
        _notice(Discrepancy.Kind.MISSING, returned.id, Kind.RETURN, returned.amount)


def _find_stuck() -> None:
    before = timezone.now() - STUCK_AFTER
    old = Q(status="pending", created_at__lt=before)
    listed = StatementLine.objects.values("reference")
    for payment in Payment.objects.filter(old).exclude(id__in=listed):
        _notice(Discrepancy.Kind.STUCK, payment.id, Kind.CHARGE, 0)
    for refund in Refund.objects.filter(old).exclude(id__in=listed):
        _notice(Discrepancy.Kind.STUCK, refund.id, Kind.REFUND, 0)
    # Settled since, by a callback.
    for found in Discrepancy.objects.filter(kind=Discrepancy.Kind.STUCK).exclude(
        status=Discrepancy.Status.RESOLVED
    ):
        owner = Payment if found.operation == Kind.CHARGE else Refund
        if not owner.objects.filter(id=found.reference, status="pending").exists():
            resolving.close(found, Discrepancy.Action.MATCHED)


def _reopen_returns_nobody_makes() -> None:
    """Returns no operator can make: their task went with the simulator."""
    operated = Payment.objects.filter(provider__in=Provider.values)
    trying = Task.objects.filter(
        kind="return_money", subject=OuterRef("id"), done_at=None
    )
    orphans = (
        Discrepancy.objects.filter(status=Discrepancy.Status.RETURNING)
        .exclude(reference__in=operated.values("id"))
        .exclude(Exists(trying))
    )
    for found_id in list(orphans.values_list("id", flat=True)):
        with transaction.atomic():
            resolving.settle_return(found_id, False)


def _notice(
    kind: Discrepancy.Kind, reference: uuid.UUID, operation: str, amount: int
) -> None:
    Discrepancy.objects.get_or_create(
        kind=kind,
        reference=reference,
        defaults={"operation": operation, "amount": amount},
    )
