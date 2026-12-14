import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone
from mbongo import AirtelError, AirtelNoAnswerError, AirtelStatus
from mbongo._core import Answer

from merchants import keys
from payments import processing, service
from payments.models import Payment
from provider import airtel
from reconciliation import matching
from reconciliation.models import Discrepancy
from refunds import processing as refund_processing
from refunds import service as refunds
from tasks import queue

from .clock import Clock


class FakeAirtel:
    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.statuses: dict[str, str] = {}
        self.silent = 0

    def collect(self, amount: int, phone: str, reference: str, *, id: str) -> str:
        self.asked.append({"amount": amount, "phone": phone, "id": id})
        self.statuses[id] = "TIP"
        if self.silent:
            self.silent -= 1
            raise AirtelNoAnswerError(id)
        return id

    def get_payment(self, id: str) -> AirtelStatus:
        if id not in self.statuses:
            raise AirtelError(Answer(200, {}, ""), "payment status")
        return AirtelStatus(id, self.statuses[id])

    def disburse(self, amount: int, phone: str, reference: str, *, id: str) -> None:
        self.asked.append({"amount": amount, "phone": phone, "id": id, "out": True})
        self.statuses[id] = "TIP"

    def get_disbursement(self, id: str) -> AirtelStatus:
        return self.get_payment(id)


@pytest.fixture
def money(monkeypatch: pytest.MonkeyPatch) -> FakeAirtel:
    fake = FakeAirtel()
    monkeypatch.setattr(airtel, "client", lambda: fake)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


def pay(phone: str = "051234567") -> Payment:
    shop = keys.create_merchant("Shop")
    payment = service.create(shop, 10_000, "order", phone=phone)
    processing.start(payment)
    return payment


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("answer", "status"),
    [("TS", "succeeded"), ("TF", "failed"), ("TE", "failed")],
)
def test_airtel_settles_the_payment_it_was_asked_for(
    clock: Clock, money: FakeAirtel, answer: str, status: str
) -> None:
    payment = pay()
    queue.run_due()
    assert payment.provider == "airtel"
    assert money.asked == [
        {"amount": 10_000, "phone": "051234567", "id": str(payment.id)}
    ]
    money.statuses[str(payment.id)] = answer
    clock.run_until_quiet()
    payment.refresh_from_db()
    assert payment.status == status
    assert len(money.asked) == 1


@pytest.mark.django_db
def test_a_lost_answer_is_asked_again_under_the_same_id(
    clock: Clock, money: FakeAirtel
) -> None:
    money.silent = 1
    payment = pay("041234567")
    queue.run_due()
    money.statuses.clear()
    clock.run_until_quiet()
    assert [a["id"] for a in money.asked] == [str(payment.id)] * 2


def callback(reference: object, status: str = "TS") -> Any:
    body = {"transaction": {"id": str(reference), "status_code": status}}
    return Client().post(
        "/callbacks/airtel", json.dumps(body), content_type="application/json"
    )


@pytest.mark.django_db
def test_the_callback_settles_from_the_status_and_not_from_its_body(
    money: FakeAirtel,
) -> None:
    payment = pay()
    queue.run_due()
    assert callback(payment.id).status_code == 200
    payment.refresh_from_db()
    assert payment.status == "pending"
    money.statuses[str(payment.id)] = "TS"
    callback(payment.id)
    payment.refresh_from_db()
    assert payment.status == "succeeded"


@pytest.mark.django_db
@pytest.mark.parametrize("reference", ["not-a-uuid", uuid.uuid4()])
def test_a_callback_for_nothing_of_ours_changes_nothing(
    money: FakeAirtel, reference: object
) -> None:
    answer = callback(reference)
    assert answer.status_code == (400 if reference == "not-a-uuid" else 200)


def settled(clock: Clock, money: FakeAirtel, answer: str) -> Payment:
    payment = pay()
    queue.run_due()
    money.statuses[str(payment.id)] = answer
    clock.run_until_quiet()
    return payment


@pytest.mark.django_db
@pytest.mark.parametrize(("answer", "status"), [("TS", "succeeded"), ("TF", "failed")])
def test_airtel_pays_a_refund_back_to_the_payer(
    clock: Clock, money: FakeAirtel, answer: str, status: str
) -> None:
    payment = settled(clock, money, "TS")
    refund = refunds.create(payment.id, 4_000)
    refund_processing.start(refund)
    queue.run_due()
    assert money.asked[-1] == {
        "amount": 4_000,
        "phone": "051234567",
        "id": str(refund.id),
        "out": True,
    }
    money.statuses[str(refund.id)] = answer
    clock.run_until_quiet()
    refund.refresh_from_db()
    assert refund.status == status
    assert len(money.asked) == 2


@pytest.mark.django_db
def test_money_taken_after_a_failure_goes_back_through_airtel(
    clock: Clock, money: FakeAirtel
) -> None:
    payment = settled(clock, money, "TF")
    money.statuses[str(payment.id)] = "TS"
    matching.run()
    queue.run_due()
    back = Discrepancy.objects.get()
    assert money.asked[-1] == {
        "amount": 10_000,
        "phone": "051234567",
        "id": str(back.id),
        "out": True,
    }
    money.statuses[str(back.id)] = "TS"
    clock.run_until_quiet()
    back.refresh_from_db()
    assert back.status == "resolved"
    clock.now += matching.STATEMENT_LAG + timedelta(minutes=1)
    matching.run()
    assert list(Discrepancy.objects.values_list("kind", flat=True)) == ["after_failure"]
