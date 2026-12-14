from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone
from mbongo import MtnDuplicateError, MtnError, MtnNoAnswerError, MtnStatus
from mbongo._core import Answer

from ledger.models import Entry
from merchants import keys
from payments import processing, service
from payments.models import Payment
from provider import mtn
from reconciliation import matching
from reconciliation.models import Discrepancy
from refunds import processing as refund_processing
from refunds import service as refunds
from tasks import queue

from .clock import Clock


class FakeMtn:
    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.statuses: dict[str, str] = {}
        self.silent = 0

    def request_to_pay(
        self, amount: int, phone: str, external_id: str, **options: Any
    ) -> str:
        return self._take({"amount": amount, "phone": phone} | options)

    def refund(self, amount: int, paid: str, external_id: str, **options: Any) -> str:
        return self._take({"amount": amount, "refunds": paid} | options)

    def _take(self, asked: dict[str, Any]) -> str:
        reference = asked["reference_id"]
        self.asked.append(asked)
        if reference in self.statuses:
            raise MtnDuplicateError(Answer(409, {}, ""), "request to pay")
        self.statuses[reference] = "PENDING"
        if self.silent:
            self.silent -= 1
            raise MtnNoAnswerError(reference)
        return str(reference)

    def get_status(self, *path: str) -> MtnStatus:
        reference_id = path[-1]
        if reference_id not in self.statuses:
            raise MtnError(Answer(404, {}, ""), "request to pay status")
        status: Any = self.statuses[reference_id]
        return MtnStatus(reference_id, status, "10000", "XAF")


@pytest.fixture
def momo(monkeypatch: pytest.MonkeyPatch) -> FakeMtn:
    fake = FakeMtn()
    monkeypatch.setattr(mtn, "collection", lambda: fake)
    monkeypatch.setattr(mtn, "disbursement", lambda: fake)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


def pay() -> Payment:
    shop = keys.create_merchant("Shop")
    payment = service.create(shop, 10_000, "order", phone="061234567")
    processing.start(payment)
    return payment


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("answer", "status"), [("SUCCESSFUL", "succeeded"), ("FAILED", "failed")]
)
def test_mtn_settles_the_payment_it_was_asked_for(
    clock: Clock, momo: FakeMtn, answer: str, status: str
) -> None:
    payment = pay()
    queue.run_due()
    assert payment.provider == "mtn"
    assert momo.asked[0]["phone"] == "242061234567"
    assert momo.asked[0]["reference_id"] == str(payment.id)
    momo.statuses[str(payment.id)] = answer
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == status
    assert len(momo.asked) == 1
    assert Entry.objects.count() == (1 if status == "succeeded" else 0)


@pytest.mark.django_db
def test_a_payment_mtn_never_settles_stays_pending(clock: Clock, momo: FakeMtn) -> None:
    payment = pay()
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == "pending"
    assert len(momo.asked) == 1


@pytest.mark.django_db
def test_a_lost_answer_is_asked_again_under_the_same_reference(
    clock: Clock, momo: FakeMtn
) -> None:
    momo.silent = 1
    payment = pay()
    queue.run_due()
    momo.statuses.clear()
    clock.run_until_quiet()
    assert [a["reference_id"] for a in momo.asked] == [str(payment.id)] * 2
    payment.refresh_from_db()
    assert payment.status == "pending"


@pytest.mark.django_db
def test_the_callback_settles_from_the_status_and_not_from_its_body(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = pay()
    queue.run_due()
    url = f"/callbacks/mtn/charge/{payment.id}"
    body = {"status": "SUCCESSFUL"}
    assert Client().put(url, body, content_type="application/json").status_code == 200
    payment.refresh_from_db()
    assert payment.status == "pending"
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    Client().put(url, body, content_type="application/json")
    payment.refresh_from_db()
    assert payment.status == "succeeded"


@pytest.mark.django_db
def test_an_unknown_kind_of_callback_is_not_found(momo: FakeMtn) -> None:
    payment = pay()
    answer = Client().post(f"/callbacks/mtn/payout/{payment.id}")
    assert answer.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(("phone", "code"), [("061234567", 201), ("071234567", 422)])
def test_the_api_takes_an_mtn_number(phone: str, code: int) -> None:
    merchant = keys.create_merchant("Shop")
    answer = Client().post(
        "/v1/payments",
        {"amount": 10_000, "reference": "order", "phone": phone},
        content_type="application/json",
        headers={
            "Authorization": f"Bearer {keys.issue(merchant)}",
            "Idempotency-Key": "k",
        },
    )
    assert answer.status_code == code
    if code == 201:
        assert answer.json()["provider"] == "mtn"
        assert answer.json()["phone"] == phone


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("answer", "status"), [("SUCCESSFUL", "succeeded"), ("FAILED", "failed")]
)
def test_mtn_gives_back_a_refund_of_its_payment(
    clock: Clock, momo: FakeMtn, answer: str, status: str
) -> None:
    payment = pay()
    queue.run_due()
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    clock.run_until_quiet()
    refund = refunds.create(payment.id, 4_000)
    refund_processing.start(refund)
    queue.run_due()
    assert momo.asked[-1]["refunds"] == str(payment.id)
    assert momo.asked[-1]["reference_id"] == str(refund.id)
    momo.statuses[str(refund.id)] = answer
    clock.run_until_quiet()
    refund.refresh_from_db()
    assert refund.status == status
    assert len(momo.asked) == 2


def settled(clock: Clock, momo: FakeMtn, answer: str) -> Payment:
    payment = pay()
    queue.run_due()
    momo.statuses[str(payment.id)] = answer
    clock.run_until_quiet()
    return payment


def found() -> list[str]:
    return list(Discrepancy.objects.values_list("kind", flat=True))


@pytest.mark.django_db
def test_reconciling_settles_what_mtn_decided_after_the_app_stopped_asking(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = pay()
    clock.run_until_quiet()
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    matching.run()
    payment.refresh_from_db()
    assert payment.status == "pending"
    clock.now = payment.created_at + matching.STUCK_AFTER + timedelta(minutes=1)
    matching.run()
    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert found() == []


@pytest.mark.django_db
def test_money_mtn_took_after_the_payment_failed_is_found(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = settled(clock, momo, "FAILED")
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    matching.run()
    assert found() == ["after_failure"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("answer", "kinds"), [("SUCCESSFUL", []), ("FAILED", ["missing"])]
)
def test_a_paid_payment_is_missing_when_mtn_says_otherwise(
    clock: Clock, momo: FakeMtn, answer: str, kinds: list[str]
) -> None:
    payment = settled(clock, momo, "SUCCESSFUL")
    momo.statuses[str(payment.id)] = answer
    clock.now += matching.STATEMENT_LAG + timedelta(minutes=1)
    matching.run()
    assert found() == kinds


@pytest.mark.django_db
def test_a_refund_mtn_gave_back_matches(clock: Clock, momo: FakeMtn) -> None:
    payment = settled(clock, momo, "SUCCESSFUL")
    refund = refunds.create(payment.id, 4_000)
    refund_processing.start(refund)
    queue.run_due()
    momo.statuses[str(refund.id)] = "SUCCESSFUL"
    clock.run_until_quiet()
    clock.now += matching.STATEMENT_LAG + timedelta(minutes=1)
    matching.run()
    assert found() == []
    momo.statuses[str(refund.id)] = "FAILED"
    matching.run()
    assert found() == []


@pytest.mark.django_db
def test_money_taken_after_a_failure_goes_back_through_mtn(
    clock: Clock, momo: FakeMtn
) -> None:
    payment = settled(clock, momo, "FAILED")
    momo.statuses[str(payment.id)] = "SUCCESSFUL"
    matching.run()
    queue.run_due()
    back = Discrepancy.objects.get()
    assert momo.asked[-1]["refunds"] == str(payment.id)
    assert momo.asked[-1]["reference_id"] == str(back.id)
    assert momo.asked[-1]["amount"] == 10_000
    momo.statuses[str(back.id)] = "SUCCESSFUL"
    clock.run_until_quiet()
    back.refresh_from_db()
    assert back.status == "resolved"
    clock.now += matching.STATEMENT_LAG + timedelta(minutes=1)
    matching.run()
    assert found() == ["after_failure"]
