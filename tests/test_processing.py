from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase
from mbongo import MtnNoAnswerError

from ledger import books
from ledger.models import Entry
from merchants import keys
from payments import processing, service
from payments.models import Payment
from provider import client, mtn
from tasks import queue
from tasks.models import Task

from .clock import Clock
from .operators import PHONE, FakeMtn


def pay(momo: FakeMtn, outcome: str = "SUCCESSFUL") -> Payment:
    payment = service.create(keys.create_merchant("Shop"), 10_000, "order", phone=PHONE)
    momo.outcomes[str(payment.id)] = outcome
    processing.start(payment)
    return payment


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("outcome", "status"), [("SUCCESSFUL", "succeeded"), ("FAILED", "failed")]
)
def test_the_operator_s_answer_settles_the_payment_once(
    clock: Clock, momo: FakeMtn, outcome: str, status: str
) -> None:
    payment = pay(momo, outcome)
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == status
    assert len(momo.asked) == 1
    assert Entry.objects.count() == int(status == "succeeded")


@pytest.mark.django_db
def test_a_payment_waits_while_the_operator_says_pending(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = pay(momo, "PENDING")
    for _ in range(3):
        queue.run_due()
        clock.now += timedelta(minutes=1)
    payment.refresh_from_db()
    assert payment.status == "pending"
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert len(momo.asked) == 1


@pytest.mark.django_db
def test_a_settled_payment_is_not_looked_at_again(clock: Clock, momo: FakeMtn) -> None:
    pay(momo)
    clock.run_until_quiet()
    assert Task.objects.filter(kind="process_payment").count() == 2


@pytest.mark.django_db
def test_a_lost_answer_is_not_asked_for_again_once_the_operator_knows(
    clock: Clock, momo: FakeMtn
) -> None:
    momo.silent = 1
    payment = pay(momo)
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert len(momo.asked) == 1


@pytest.mark.django_db
def test_an_operator_that_never_answers_leaves_the_payment_pending(
    clock: Clock, momo: FakeMtn, monkeypatch: pytest.MonkeyPatch
) -> None:
    def silent(*path: str) -> Any:
        raise MtnNoAnswerError(path[-1])

    monkeypatch.setattr(momo, "get_status", silent)
    payment = pay(momo)
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "pending"
    assert len(momo.asked) == len(client.RETRIES) + 1


@pytest.mark.django_db
def test_a_payment_the_operator_refuses_fails_at_once(
    clock: Clock, momo: FakeMtn
) -> None:
    momo.refusing = 400
    payment = pay(momo)
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "failed"
    assert len(momo.asked) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("code", [401, 429])
def test_a_refusal_that_says_nothing_of_the_payment_is_tried_again(
    clock: Clock, momo: FakeMtn, code: int
) -> None:
    momo.refusing = code
    payment = pay(momo)
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "pending"
    assert len(momo.asked) == len(client.RETRIES) + 1


class Crash(Exception):
    pass


@pytest.mark.django_db
def test_crashes_do_not_multiply_the_tries(
    clock: Clock, momo: FakeMtn, monkeypatch: pytest.MonkeyPatch
) -> None:
    payment = pay(momo)

    def crash(*args: Any, **options: Any) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(momo, "request_to_pay", crash)
        for _ in range(5):
            queue.run_due()
    assert Task.objects.filter(subject=payment.id).count() == 2


@pytest.mark.django_db
def test_an_operator_that_changes_its_mind_changes_nothing(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = pay(momo)
    clock.run_until_quiet()
    processing.settle(payment.id, False)
    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert Entry.objects.count() == 1


CRASH_POINTS: list[tuple[Any, str]] = [
    (mtn.backend, "ask"),
    (mtn.backend, "outcome"),
    (service, "succeed"),
    (service, "fail"),
]


def crashing(real: Callable[..., Any], crashes: Iterator[str]) -> Callable[..., Any]:
    def maybe(*args: Any) -> Any:
        when = next(crashes, "no")
        if when == "before":
            raise Crash
        result = real(*args)
        if when == "after":
            raise Crash
        return result

    return maybe


class AnySession(TestCase):
    @given(
        outcomes=st.lists(
            st.sampled_from(["SUCCESSFUL", "FAILED"]), min_size=1, max_size=5
        ),
        silent=st.integers(min_value=0, max_value=3),
        crashes=st.lists(st.sampled_from(["no", "before", "after"]), max_size=15),
        strays=st.lists(st.integers(min_value=0, max_value=4), max_size=5),
    )
    @settings(max_examples=100, deadline=None)
    def test_charges_once_and_keeps_the_books_balanced(
        self, outcomes: list[str], silent: int, crashes: list[str], strays: list[int]
    ) -> None:
        """Any mix of answers, lost answers, crashes and repeated calls."""
        momo = FakeMtn()
        momo.silent = silent
        with pytest.MonkeyPatch.context() as patch:
            clock = Clock()
            patch.setattr(timezone, "now", clock)
            patch.setattr(mtn, "collection", lambda: momo)
            left = iter(crashes)
            for owner, name in CRASH_POINTS:
                patch.setattr(owner, name, crashing(getattr(owner, name), left))
            payments = [pay(momo, outcome) for outcome in outcomes]
            for stray in strays:
                if stray < len(payments):
                    queue.add("process_payment", payments[stray].id, timedelta())
                    queue.add("process_payment", payments[stray].id, timedelta())
            clock.run_until_quiet()
        for payment, outcome in zip(payments, outcomes, strict=True):
            payment.refresh_from_db()
            asked = [a for a in momo.asked if a["reference_id"] == str(payment.id)]
            assert len(asked) == 1
            settled = "succeeded" if outcome == "SUCCESSFUL" else "failed"
            assert payment.status == settled
            kinds = list(payment.events.order_by("id").values_list("kind", flat=True))
            assert kinds == ["created", payment.status]
        paid = sum(p.amount for p in payments if p.status == "succeeded")
        totals = books.trial_balance()
        assert sum(totals.values()) == 0
        assert totals.get("provider", 0) == paid
        assert Entry.objects.count() == sum(p.status == "succeeded" for p in payments)
