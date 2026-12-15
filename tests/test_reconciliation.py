import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError
from django.utils import timezone
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase
from mbongo import MtnNoAnswerError

from accounts.models import User
from ledger import books
from merchants import keys
from merchants.models import Merchant
from payments import processing
from payments import service as payments
from payments.models import Payment
from provider import mtn
from provider.models import Kind
from reconciliation import matching, resolving
from reconciliation.models import Discrepancy, StatementLine
from refunds import processing as refund_processing
from refunds import service as refunds
from refunds.models import Refund
from tasks import queue

from .clock import Clock
from .conftest import Together
from .operators import PHONE, FakeMtn


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


@pytest.fixture
def shop(db: None) -> Merchant:
    return keys.create_merchant("Shop")


@pytest.fixture(autouse=True)
def paying(momo: FakeMtn) -> FakeMtn:
    momo.default = "SUCCESSFUL"
    return momo


def pay(shop: Merchant, momo: FakeMtn, outcome: str = "SUCCESSFUL") -> Payment:
    payment = payments.create(shop, 10_000, "order", phone=PHONE)
    momo.outcomes[str(payment.id)] = outcome
    processing.start(payment)
    return payment


def give_back(payment: Payment, momo: FakeMtn, outcome: str = "SUCCESSFUL") -> Refund:
    refund = refunds.create(payment.id, 4_000)
    momo.outcomes[str(refund.id)] = outcome
    refund_processing.start(refund)
    return refund


def paid(shop: Merchant, clock: Clock, momo: FakeMtn) -> Payment:
    payment = pay(shop, momo)
    clock.run_until_quiet()
    return payment


def stated(reference: uuid.UUID, amount: int, kind: str = Kind.CHARGE) -> None:
    moved_at = timezone.now()
    StatementLine.objects.create(
        reference=reference, kind=kind, amount=amount, moved_at=moved_at
    )


def says(momo: FakeMtn, reference: uuid.UUID, status: str) -> None:
    momo.statuses[str(reference)] = status


def totals() -> dict[str, int]:
    return {code.split(":")[0]: n for code, n in books.trial_balance().items()}


def in_statement() -> int:
    lines = StatementLine.objects.all()
    return sum(n.amount if n.kind == Kind.CHARGE else -n.amount for n in lines)


def check_books() -> None:
    """What the provider holds is what its statement says, but for what is missing."""
    missing = sum(
        -found.amount
        for found in Discrepancy.objects.filter(
            kind="missing", resolution=None
        ).exclude(action="matched")
    )
    assert totals().get("provider", 0) == in_statement() + missing
    assert sum(totals().values()) == 0


def who(name: str) -> User:
    email = f"{name.lower()}@tallypay.test"
    made = {"name": name, "role": "operator", "password": "!"}
    return User.objects.get_or_create(email=email, defaults=made)[0]


def keys_user(shop: Merchant) -> User:
    return User.objects.create_user("o@s.test", None, role="owner", merchant=shop)


def approve(found_id: uuid.UUID, name: str) -> Discrepancy:
    proposal = Discrepancy.objects.get(id=found_id).proposal
    return resolving.approve(found_id, who(name), proposal)


def go(clock: Clock) -> None:
    clock.run_until_quiet()
    clock.now += timedelta(hours=9)
    matching.run()
    clock.run_until_quiet()
    matching.run()
    check_books()


def extra(shop: Merchant, clock: Clock, momo: FakeMtn) -> Discrepancy:
    payment = paid(shop, clock, momo)
    stated(payment.id, 10_500)
    go(clock)
    return Discrepancy.objects.get()


def not_there(shop: Merchant, clock: Clock, momo: FakeMtn) -> Payment:
    """Settled by a callback, while the operator says it failed."""
    payment = pay(shop, momo, "PENDING")
    clock.run_until_quiet()
    processing.settle(payment.id, True)
    says(momo, payment.id, "FAILED")
    return payment


@pytest.mark.parametrize("outcome", ["SUCCESSFUL", "FAILED"])
def test_nothing_is_reported_when_all_went_well(
    shop: Merchant, clock: Clock, momo: FakeMtn, outcome: str
) -> None:
    paid(shop, clock, momo)
    payment = pay(shop, momo, outcome)
    clock.run_until_quiet()
    payment.refresh_from_db()
    if payment.status == "succeeded":
        give_back(payment, momo)
    go(clock)
    assert not Discrepancy.objects.exists()
    assert not StatementLine.objects.filter(matched_at=None).exists()


def test_a_silent_payment_is_settled_by_the_operator_s_status(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = pay(shop, momo, "PENDING")
    clock.run_until_quiet()
    says(momo, payment.id, "SUCCESSFUL")
    go(clock)
    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert not Discrepancy.objects.exists()


def test_money_taken_after_a_failure_goes_back_by_itself(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = pay(shop, momo, "FAILED")
    clock.run_until_quiet()
    says(momo, payment.id, "SUCCESSFUL")
    go(clock)
    payment.refresh_from_db()
    assert payment.status == "failed"
    found = Discrepancy.objects.get()
    assert (found.kind, found.status) == ("after_failure", "resolved")
    assert found.approved_by == "policy"
    returned = [asked for asked in momo.asked if "refunds" in asked]
    assert [(r["amount"], r["refunds"]) for r in returned] == [
        (10_000, str(payment.id))
    ]
    assert totals()["provider"] == totals()["suspense"] == 0


def test_more_money_than_asked_waits_in_suspense(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = extra(shop, clock, momo)
    assert (found.kind, found.amount, found.status) == ("wrong_amount", 500, "open")
    assert resolving.allowed(found) == {"credit", "return", "write_off"}
    assert totals()["suspense"] == -500
    assert totals()["merchant"] == -9_800


def test_unknown_money_waits_in_suspense_for_a_person(
    shop: Merchant, clock: Clock
) -> None:
    stated(uuid.uuid4(), 10_000)
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.kind, found.amount, found.status) == ("unknown", 10_000, "open")
    assert resolving.allowed(found) == {"write_off"}
    assert totals()["suspense"] == -10_000


def test_money_in_suspense_is_given_back(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = extra(shop, clock, momo)
    resolving.propose(found.id, "return", who("Ange"), "Charged too much")
    approve(found.id, "Merveille")
    go(clock)
    found.refresh_from_db()
    assert found.status == "resolved"
    assert momo.asked[-1]["amount"] == 500
    assert totals()["suspense"] == 0
    assert totals()["provider"] == 10_000
    assert Discrepancy.objects.count() == 1


def test_money_in_suspense_goes_to_the_merchant_when_it_is_known(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = extra(shop, clock, momo)
    resolving.propose(found.id, "credit", who("Ange"), "A tip")
    approve(found.id, "Merveille")
    assert totals()["merchant"] == -10_300
    assert totals()["suspense"] == 0
    go(clock)


def test_a_payment_the_operator_does_not_show_is_missing_only_after_a_while(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    not_there(shop, clock, momo)
    matching.run()
    assert not Discrepancy.objects.exists()
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.kind, found.amount) == ("missing", -10_000)
    resolving.propose(found.id, "write_off", who("Ange"), "Lost")
    approve(found.id, "Merveille")
    assert totals()["provider"] == 0
    assert totals()["differences"] == 10_000
    assert totals()["merchant"] == -9_800
    go(clock)


def test_a_missing_payment_that_appears_is_closed(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = not_there(shop, clock, momo)
    go(clock)
    says(momo, payment.id, "SUCCESSFUL")
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.status, found.action) == ("resolved", "matched")


def test_one_that_appears_once_written_off_is_reported_again(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = not_there(shop, clock, momo)
    go(clock)
    found = Discrepancy.objects.get()
    resolving.propose(found.id, "write_off", who("Ange"), "Lost")
    approve(found.id, "Merveille")
    says(momo, payment.id, "SUCCESSFUL")
    go(clock)
    late = Discrepancy.objects.get(kind="late")
    assert late.amount == 10_000
    resolving.propose(late.id, "write_off", who("Ange"), "Found")
    approve(late.id, "Merveille")
    assert totals()["differences"] == totals()["suspense"] == 0
    go(clock)


def test_a_payment_the_operator_never_got_is_stuck_then_failed(
    shop: Merchant, clock: Clock, momo: FakeMtn, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost(*args: Any, **options: Any) -> None:
        raise MtnNoAnswerError(options["reference_id"])

    payment = pay(shop, momo)
    with monkeypatch.context() as patch:
        patch.setattr(momo, "request_to_pay", lost)
        go(clock)
    found = Discrepancy.objects.get()
    assert (found.kind, found.status) == ("stuck", "open")
    resolving.propose(found.id, "fail", who("Ange"), "Never reached them")
    approve(found.id, "Merveille")
    payment.refresh_from_db()
    assert payment.status == "failed"


def test_a_stuck_payment_that_settles_is_closed(shop: Merchant, clock: Clock) -> None:
    payment = payments.create(shop, 100, "order", phone=PHONE)
    go(clock)
    processing.settle(payment.id, False)
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.status, found.action) == ("resolved", "matched")


def refund_that_is(fault: str, payment: Payment, clock: Clock, momo: FakeMtn) -> Refund:
    first = {"silent": "PENDING", "after_failure": "FAILED", "missing": "PENDING"}
    refund = give_back(payment, momo, first.get(fault, "SUCCESSFUL"))
    clock.run_until_quiet()
    if fault in ("silent", "after_failure"):
        says(momo, refund.id, "SUCCESSFUL")
    elif fault == "missing":
        refunds.succeed(refund.id)
        says(momo, refund.id, "FAILED")
    elif fault == "wrong_amount":
        stated(refund.id, 4_500, Kind.REFUND)
    elif fault == "unknown":
        stated(uuid.uuid4(), 4_000, Kind.REFUND)
    return refund


@pytest.mark.parametrize(
    ("fault", "kind", "amount"),
    [
        ("silent", None, 0),
        ("after_failure", "after_failure", -4_000),
        ("wrong_amount", "wrong_amount", -500),
        ("unknown", "unknown", -4_000),
        ("missing", "missing", 4_000),
    ],
)
def test_the_faults_of_refunds_are_found_and_written_off(
    shop: Merchant,
    clock: Clock,
    momo: FakeMtn,
    fault: str,
    kind: str | None,
    amount: int,
) -> None:
    payment = paid(shop, clock, momo)
    refund = refund_that_is(fault, payment, clock, momo)
    go(clock)
    refund.refresh_from_db()
    if kind is None:
        assert refund.status == "succeeded"
        assert not Discrepancy.objects.exists()
        return
    found = Discrepancy.objects.get()
    assert (found.kind, found.amount) == (kind, amount)
    assert resolving.allowed(found) == {"write_off"}
    resolving.propose(found.id, "write_off", who("Ange"), "Too small to chase")
    approve(found.id, "Merveille")
    assert totals().get("suspense", 0) == 0
    assert totals()["differences"] == -amount
    go(clock)


def test_a_return_the_operator_does_not_show_is_missing(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = pay(shop, momo, "FAILED")
    clock.run_until_quiet()
    says(momo, payment.id, "SUCCESSFUL")
    matching.run()
    clock.run_until_quiet()
    returned = Discrepancy.objects.get()
    assert returned.status == "resolved"
    says(momo, returned.id, "FAILED")
    go(clock)
    found = Discrepancy.objects.get(kind="missing")
    assert (found.operation, found.amount) == ("return", 10_000)


def test_the_amount_comes_from_the_operator(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = payments.create(shop, 10_000, "order", phone=PHONE)
    momo.amounts[str(payment.id)] = 10_500
    processing.start(payment)
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.kind, found.amount) == ("wrong_amount", 500)


def test_a_payment_the_operator_does_not_answer_about_is_not_missing(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    not_there(shop, clock, momo)
    momo.unreachable = True
    clock.now += timedelta(hours=9)
    matching.run()
    assert not Discrepancy.objects.exists()
    momo.unreachable = False
    matching.run()
    assert Discrepancy.objects.get().kind == "missing"


def returning(shop: Merchant, clock: Clock, momo: FakeMtn) -> Discrepancy:
    """Money given back whose outcome never came."""
    payment = pay(shop, momo, "FAILED")
    clock.run_until_quiet()
    says(momo, payment.id, "SUCCESSFUL")
    matching.run()
    momo.unreachable = True
    clock.run_until_quiet()
    momo.unreachable = False
    found = Discrepancy.objects.get()
    assert found.status == "returning"
    return found


def test_a_return_whose_answer_was_lost_is_settled_by_its_status(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = returning(shop, clock, momo)
    go(clock)
    found.refresh_from_db()
    assert (found.status, found.action) == ("resolved", "return")
    assert totals()["suspense"] == 0


def test_a_return_that_failed_unseen_is_opened_again(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = returning(shop, clock, momo)
    says(momo, found.id, "FAILED")
    matching.run()
    found.refresh_from_db()
    assert (found.status, found.action) == ("open", "")
    assert resolving.allowed(found) == {"credit", "return", "write_off"}


def test_a_refund_the_operator_never_got_is_stuck_then_failed(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = paid(shop, clock, momo)
    refund = refunds.create(payment.id, 4_000)
    go(clock)
    found = Discrepancy.objects.get()
    assert (found.kind, found.operation) == ("stuck", "refund")
    resolving.propose(found.id, "fail", who("Ange"), "Never reached them")
    approve(found.id, "Merveille")
    refund.refresh_from_db()
    assert refund.status == "failed"
    assert totals()["merchant"] == -9_800


def test_two_people_are_needed(shop: Merchant, clock: Clock, momo: FakeMtn) -> None:
    found = extra(shop, clock, momo)
    outsider = keys_user(shop)
    for action, by, note in (
        ("fail", who("Ange"), "why"),
        ("credit", outsider, "why"),
        ("credit", who("Ange"), ""),
    ):
        with pytest.raises(resolving.NotPossible):
            resolving.propose(found.id, action, by, note)
    with pytest.raises(resolving.NotPossible):
        approve(found.id, "Merveille")
    resolving.propose(found.id, "credit", who("Ange"), "A tip")
    gone = who("Gone")
    gone.is_active = False
    for by in (who("Ange"), outsider, gone):
        with pytest.raises(resolving.NotPossible):
            resolving.approve(found.id, by, 1)
        assert Discrepancy.objects.get().status == "proposed"
    with pytest.raises(resolving.NotPossible):
        resolving.reject(found.id, outsider, 1)
    with pytest.raises(IntegrityError):
        Discrepancy.objects.update(approved_by=who("Ange").email)


def test_nobody_approves_another_proposal_than_they_read(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = extra(shop, clock, momo)
    resolving.propose(found.id, "credit", who("Ange"), "A tip")
    resolving.reject(found.id, who("Ange"), 1)
    resolving.propose(found.id, "write_off", who("Ange"), "Small")
    for step in (resolving.approve, resolving.reject):
        with pytest.raises(resolving.NotPossible):
            step(found.id, who("Merveille"), 1)
    resolving.approve(found.id, who("Merveille"), 2)


def test_a_rejected_proposal_can_be_made_again(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    found = extra(shop, clock, momo)
    resolving.propose(found.id, "credit", who("Ange"), "A tip")
    resolving.reject(found.id, who("Merveille"), 1)
    resolving.propose(found.id, "write_off", who("Merveille"), "Small")
    approve(found.id, "Ange")
    with pytest.raises(resolving.NotPossible):
        approve(found.id, "Ange")


def test_approvals_at_the_same_time_move_the_money_once(together: Together) -> None:
    shop = keys.create_merchant("Shop")
    payment = payments.create(shop, 10_000, "order", phone=PHONE)
    payments.succeed(payment.id)
    stated(payment.id, 10_500)
    matching.run()
    found = Discrepancy.objects.get()
    resolving.propose(found.id, "credit", who("Ange"), "A tip")
    merveille = who("Merveille")
    outcomes = together(6, lambda: resolving.approve(found.id, merveille, 1).status)
    assert outcomes.count("resolved") == 1
    assert totals()["merchant"] == -10_300


def test_runs_at_the_same_time_report_once(
    together: Together, caplog: pytest.LogCaptureFixture
) -> None:
    shop = keys.create_merchant("Shop")
    payment = payments.create(shop, 10_000, "order", phone=PHONE)
    payments.succeed(payment.id)
    stated(payment.id, 10_500)
    stated(uuid.uuid4(), 10_000)
    outcomes = together(6, matching.run)
    assert not [o for o in outcomes if isinstance(o, Exception)]
    assert Discrepancy.objects.count() == 2
    assert caplog.records == []
    assert totals()["suspense"] == -10_500
    check_books()


def test_payments_made_before_the_operators_are_never_looked_up(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    stuck = payments.create(shop, 10_000, "order", phone=PHONE)
    paid = payments.create(shop, 10_000, "order", phone=PHONE)
    Payment.objects.update(provider="simulator")
    payments.succeed(paid.id)
    stated(paid.id, 10_500)
    go(clock)
    assert not momo.asked
    found = {d.reference: d for d in Discrepancy.objects.all()}
    assert found[stuck.id].kind == "stuck"
    assert resolving.allowed(found[paid.id]) == {"credit", "write_off"}


def test_a_return_no_operator_can_make_is_reopened(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    paid = payments.create(shop, 10_000, "order", phone=PHONE)
    Payment.objects.update(provider="simulator")
    payments.succeed(paid.id)
    stated(paid.id, 10_000)
    returning = Discrepancy.objects.create(
        kind="unknown",
        status="returning",
        action="return",
        reference=paid.id,
        operation=Kind.CHARGE,
        amount=500,
    )
    go(clock)
    returning.refresh_from_db()
    assert (returning.status, returning.action) == ("open", "")
    assert "return" not in resolving.allowed(returning)


def test_a_line_that_cannot_be_matched_does_not_stop_the_others(
    shop: Merchant, clock: Clock
) -> None:
    for kind in (Kind.RETURN, Kind.CHARGE):
        stated(uuid.uuid4(), 5, kind)
    matching.run()
    assert Discrepancy.objects.get().kind == "unknown"
    assert StatementLine.objects.get(matched_at=None).kind == Kind.RETURN


def test_the_commands_reconcile_and_list(
    shop: Merchant, clock: Clock, momo: FakeMtn
) -> None:
    payment = paid(shop, clock, momo)
    stated(payment.id, 10_500)
    out = StringIO()
    call_command("reconcile", stdout=out)
    assert "1 waiting" in out.getvalue()
    call_command("discrepancies", stdout=out)
    found = Discrepancy.objects.get()
    assert (
        f"{found.id} wrong_amount +500 open credit/return/write_off" in out.getvalue()
    )


FATES = ["paid", "declined", "late", "after_failure", "lost", "not_there"]
FIRST = {"paid": "SUCCESSFUL", "declined": "FAILED", "after_failure": "FAILED"}


def befall(fate: str, reference: uuid.UUID, momo: FakeMtn) -> None:
    if fate in ("late", "after_failure"):
        says(momo, reference, "SUCCESSFUL")
    elif fate == "not_there":
        says(momo, reference, "FAILED")


class AnyDay(TestCase):
    @given(
        day=st.lists(
            st.tuples(st.sampled_from(FATES), st.sampled_from([None, *FATES])),
            min_size=1,
            max_size=5,
        ),
        choices=st.lists(
            st.integers(min_value=0, max_value=5), min_size=10, max_size=10
        ),
    )
    @settings(max_examples=60, deadline=None)
    def test_ends_with_books_that_match_the_operator(
        self, day: list[tuple[str, str | None]], choices: list[int]
    ) -> None:
        """Any mix of payments, refunds and faults, resolved in any way."""
        momo = FakeMtn()
        momo.default = "SUCCESSFUL"
        with pytest.MonkeyPatch.context() as patch:
            clock = Clock()
            patch.setattr(timezone, "now", clock)
            patch.setattr(mtn, "collection", lambda: momo)
            patch.setattr(mtn, "disbursement", lambda: momo)
            shop = keys.create_merchant("Shop")
            made = [pay(shop, momo, FIRST.get(fate, "PENDING")) for fate, _ in day]
            clock.run_until_quiet()
            for payment, (fate, _) in zip(made, day, strict=True):
                if fate == "not_there":
                    processing.settle(payment.id, True)
                befall(fate, payment.id, momo)
            given_back = []
            for payment, (_, then) in zip(made, day, strict=True):
                payment.refresh_from_db()
                if then and payment.status == "succeeded":
                    refund = give_back(payment, momo, FIRST.get(then, "PENDING"))
                    given_back.append((refund, then))
            clock.run_until_quiet()
            for refund, fate in given_back:
                if fate == "not_there":
                    refunds.succeed(refund.id)
                befall(fate, refund.id, momo)
            go(clock)
            left = iter(choices * 10)
            for found in Discrepancy.objects.filter(status="open"):
                actions = sorted(resolving.allowed(found))
                action = actions[next(left) % len(actions)]
                resolving.propose(found.id, action, who("Ange"), "x")
                approve(found.id, "Merveille")
            go(clock)
            assert queue.run_due() == 0
        assert not Discrepancy.objects.exclude(status="resolved").exists()
        assert totals().get("suspense", 0) == 0
        assert totals().get("refunds", 0) == 0
        assert totals().get("provider", 0) == in_statement()


def test_the_operator_is_asked_about_several_payments_at_once(
    shop: Merchant, clock: Clock, momo: FakeMtn, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid(shop, clock, momo)
    paid(shop, clock, momo)
    both = threading.Barrier(2, timeout=5)
    seen = mtn.backend.seen

    def waiting(kind: str, reference: uuid.UUID) -> Any:
        both.wait()
        return seen(kind, reference)

    monkeypatch.setattr(mtn.backend, "seen", waiting)
    matching.run()
    assert StatementLine.objects.count() == 2
