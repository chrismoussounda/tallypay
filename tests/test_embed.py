import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client, override_settings
from mbongo._core import Answer
from mbongo.testing import MbongoAdminError, PhoneLink

from payments import service
from payments.models import Payment
from provider import faults

from .test_dashboard import Shop, ago, browser

LINK = "http://mbongo.test/_mbongo/embed/abc"


class FakeMbongo:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []
        self.down = False

    def phone_link(self, operator: str, number: str, origin: str) -> PhoneLink:
        self.asked.append((operator, number, origin))
        if self.down:
            raise MbongoAdminError(Answer(503, {}, ""), "phone link")
        return PhoneLink(LINK, origin, "2026-12-14T12:05:00Z")


@pytest.fixture
def mbongo(monkeypatch: pytest.MonkeyPatch) -> FakeMbongo:
    fake = FakeMbongo()
    monkeypatch.setattr(faults, "mbongo", lambda: fake)
    return fake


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


def test_the_simulated_provider_needs_no_link(shop: Shop, mbongo: FakeMbongo) -> None:
    create(shop, "")
    assert Payment.objects.get(reference="order-9").provider == "simulator"
    assert mbongo.asked == []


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
