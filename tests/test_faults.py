from collections.abc import Iterator
from typing import Any

import pytest
from django.test import Client, override_settings
from django.utils import timezone
from mbongo._core import Answer
from mbongo.testing import MbongoAdminError

from merchants import keys
from payments import processing, service
from provider import airtel, faults, mtn
from provider.models import Scenario

from .clock import Clock
from .test_airtel import FakeAirtel
from .test_mtn import FakeMtn


class FakeFaults:
    def __init__(self) -> None:
        self.added: list[dict[str, Any]] = []
        self.down = False

    def add(self, operator: str, fault: str, **options: Any) -> None:
        if self.down:
            raise MbongoAdminError(Answer(503, {}, ""), "fault rule")
        self.added.append({"operator": operator, "fault": fault} | options)


class FakeMbongo:
    def __init__(self) -> None:
        self.faults = FakeFaults()


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> FakeFaults:
    fake = FakeMbongo()
    monkeypatch.setattr(faults, "mbongo", lambda: fake)
    momo, money = FakeMtn(), FakeAirtel()
    monkeypatch.setattr(mtn, "collection", lambda: momo)
    monkeypatch.setattr(airtel, "client", lambda: money)
    return fake.faults


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


def pay(phone: str, scenario: str) -> None:
    shop = keys.create_merchant("Shop")
    processing.start(service.create(shop, 10_000, "order", scenario, phone))


@pytest.mark.django_db
@override_settings(MTN_API_USER="mtn-user", AIRTEL_CLIENT_ID="airtel-app")
@pytest.mark.parametrize(
    ("phone", "scenario", "rule"),
    [
        (
            "061234567",
            Scenario.SLOW,
            {
                "operator": "mtn",
                "fault": "slow",
                "client": "mtn-user",
                "operation": "requesttopay",
                "phone": "242061234567",
                "delay_seconds": 60,
            },
        ),
        (
            "051234567",
            Scenario.NO_CALLBACK,
            {
                "operator": "airtel",
                "fault": "callback_never",
                "client": "airtel-app",
                "operation": "callback",
                "phone": "051234567",
                "delay_seconds": None,
            },
        ),
    ],
)
def test_a_scenario_becomes_one_mbongo_rule_for_the_payer(
    clock: Clock, rules: FakeFaults, phone: str, scenario: str, rule: dict[str, Any]
) -> None:
    pay(phone, scenario)
    clock.run_until_quiet()
    assert rules.added == [rule]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("phone", "scenario"),
    [("061234567", Scenario.NORMAL), ("", Scenario.SLOW)],
)
def test_no_rule_without_a_fault_or_an_operator(
    clock: Clock, rules: FakeFaults, phone: str, scenario: str
) -> None:
    pay(phone, scenario)
    clock.run_until_quiet()
    assert rules.added == []


@pytest.mark.django_db
def test_mbongo_refusing_the_rule_still_charges(
    clock: Clock, rules: FakeFaults, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeMtn()
    monkeypatch.setattr(mtn, "collection", lambda: fake)
    rules.down = True
    pay("061234567", Scenario.ANSWER_LOST)
    clock.run_until_quiet()
    assert len(fake.asked) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("scenario", "code"), [(Scenario.ANSWER_LOST, 201), (Scenario.SILENT, 422)]
)
def test_the_api_takes_only_scenarios_an_operator_can_play(
    rules: FakeFaults, scenario: str, code: int
) -> None:
    merchant = keys.create_merchant("Shop")
    body = {"amount": 1_000, "reference": "o", "phone": "061234567"}
    answer = Client().post(
        "/v1/payments",
        body | {"scenario": scenario},
        content_type="application/json",
        headers={
            "Authorization": f"Bearer {keys.issue(merchant)}",
            "Idempotency-Key": "k",
        },
    )
    assert answer.status_code == code
