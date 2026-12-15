import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client, override_settings

from idempotency.models import IdempotencyRecord
from payments import service
from payments.models import Payment

from .operators import LINK, FakeMbongo
from .test_dashboard import Shop, ago, browser


@pytest.fixture
def shop(db: None) -> Shop:
    return Shop()


def create(
    shop: Shop, phone: str, scenario: str = "normal", client: Client | None = None
) -> Any:
    sent = {
        "once": str(uuid.uuid4()),
        "amount": "5000",
        "reference": "order-9",
        "phone": phone,
        "scenario": scenario,
    }
    client = client or browser(shop.user("owner"))
    return client.post("/app/payments/new", sent)


@override_settings(MBONGO_URL="http://mbongo.test")
@pytest.mark.parametrize(
    ("phone", "asked"),
    [
        ("061234567", ("mtn", "242061234567", "http://testserver")),
        ("051234567", ("airtel", "051234567", "http://testserver")),
    ],
)
def test_the_payer_approves_in_a_frame_on_the_payment_page(
    shop: Shop, mbongo: FakeMbongo, phone: str, asked: tuple[str, str, str]
) -> None:
    client = browser(shop.user("owner"))
    create(shop, phone, client=client)
    assert mbongo.asked == [asked]
    made = Payment.objects.get(reference="order-9")
    page = client.get(f"/app/payments/{made.id}")
    text = page.content.decode()
    assert f'data-link="{LINK}"' in text
    assert 'src="http://mbongo.test/_mbongo/embed.js"' in text
    assert phone in text


def test_the_link_is_asked_once_the_form_is_answered(
    shop: Shop, mbongo: FakeMbongo, monkeypatch: pytest.MonkeyPatch
) -> None:
    answered: list[bool] = []
    asked = mbongo.phone_link

    def phone_link(*args: Any) -> Any:
        answered.append(IdempotencyRecord.objects.exclude(response={}).exists())
        return asked(*args)

    monkeypatch.setattr(mbongo, "phone_link", phone_link)
    create(shop, "061234567")
    assert answered == [True]


def test_a_payment_waiting_on_the_phone_asks_again_while_the_prompt_lives(
    shop: Shop, mbongo: FakeMbongo
) -> None:
    client = browser(shop.user("owner"))
    with ago(timedelta(minutes=3)):
        create(shop, "061234567", client=client)
    made = Payment.objects.get(reference="order-9")
    assert "every 3s" in client.get(f"/app/payments/{made.id}").content.decode()
    with ago(timedelta(minutes=7)):
        create(shop, "061234567", client=client)
    late = Payment.objects.filter(reference="order-9").exclude(id=made.id).get()
    assert "every 3s" not in client.get(f"/app/payments/{late.id}").content.decode()


def test_a_settled_payment_shows_no_frame(shop: Shop, mbongo: FakeMbongo) -> None:
    client = browser(shop.user("owner"))
    create(shop, "061234567", client=client)
    made = Payment.objects.get(reference="order-9")
    service.succeed(made.id)
    page = client.get(f"/app/payments/{made.id}")
    assert "phone-prompt" not in page.content.decode()


def test_without_a_link_the_payment_is_still_made(
    shop: Shop, mbongo: FakeMbongo
) -> None:
    mbongo.down = True
    client = browser(shop.user("owner"))
    create(shop, "061234567", client=client)
    made = Payment.objects.get(reference="order-9")
    page = client.get(f"/app/payments/{made.id}")
    assert "phone-prompt" not in page.content.decode()


def test_a_payment_needs_the_payers_phone(shop: Shop) -> None:
    assert create(shop, "").status_code == 422
    assert not Payment.objects.filter(reference="order-9").exists()


def test_a_scenario_no_operator_plays_is_refused(
    shop: Shop, mbongo: FakeMbongo
) -> None:
    assert create(shop, "061234567", "silent").status_code == 422
    assert not Payment.objects.filter(reference="order-9").exists()


def test_the_policy_lets_mbongo_frame_its_prompt(shop: Shop) -> None:
    page = browser(shop.user("owner")).get("/app/overview")
    policy = page["Content-Security-Policy"]
    assert "frame-src http://localhost:8080" in policy
    assert "script-src 'self' http://localhost:8080" in policy
