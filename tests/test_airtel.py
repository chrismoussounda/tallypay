import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client

from merchants import keys
from payments import processing, service
from payments.models import Payment
from provider.airtel import AirtelBackend
from provider.backends import NoAnswer, Order
from provider.models import Kind
from reconciliation import matching
from reconciliation.models import Discrepancy
from refunds import processing as refund_processing
from refunds import service as refunds
from tasks import queue

from .clock import Clock
from .operators import FakeAirtel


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


def test_a_payout_without_the_app_s_pin_is_not_sent(
    money: FakeAirtel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pinless(*args: Any, **kwargs: Any) -> None:
        raise ValueError("this call needs the app's pin")

    monkeypatch.setattr(money, "disburse", pinless)
    order = Order(Kind.REFUND, uuid.uuid4(), 5_000, {"phone": "051234567"})
    with pytest.raises(NoAnswer):
        AirtelBackend().ask(order)
