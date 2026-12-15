from collections.abc import Iterator
from typing import Any

import pytest
from django.test import Client, override_settings
from django.utils import timezone, translation
from mbongo._core import Answer
from mbongo.testing import FaultRule, MbongoAdminError

from dashboard.words import WORDS
from merchants import keys
from payments import processing, service
from provider import airtel, faults, mtn
from provider.models import Scenario
from refunds import processing as refund_processing
from refunds import service as refunds

from .clock import Clock
from .operators import FakeAirtel, FakeMtn


class FakeFaults:
    def __init__(self) -> None:
        self.added: list[dict[str, Any]] = []
        self.held: list[FaultRule] = []
        self.down = False

    def add(self, operator: str, fault: str, **options: Any) -> None:
        if self.down:
            raise MbongoAdminError(Answer(503, {}, ""), "fault rule")
        self.added.append({"operator": operator, "fault": fault} | options)

    def list(self) -> list[FaultRule]:
        if self.down:
            raise MbongoAdminError(Answer(503, {}, ""), "fault rules")
        return list(self.held)

    def remove(self, id: int) -> None:
        self.held = [rule for rule in self.held if rule.id != id]


class FakeMbongo:
    def __init__(self) -> None:
        self.faults = FakeFaults()


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> FakeFaults:
    fake = FakeMbongo()
    monkeypatch.setattr(faults, "mbongo", lambda: fake)
    momo, money = FakeMtn(), FakeAirtel()
    monkeypatch.setattr(mtn, "collection", lambda: momo)
    monkeypatch.setattr(mtn, "disbursement", lambda: momo)
    monkeypatch.setattr(airtel, "client", lambda: money)
    return fake.faults


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


def pay(phone: str, scenario: str) -> None:
    shop = keys.create_merchant("Shop")
    processing.start(service.create(shop, 10_000, "order", scenario, phone=phone))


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
@override_settings(MTN_DISBURSEMENT_API_USER="mtn-payouts", AIRTEL_CLIENT_ID="app")
@pytest.mark.parametrize(
    ("phone", "operator", "client", "operation", "number"),
    [
        ("061234567", "mtn", "mtn-payouts", "refund", None),
        ("051234567", "airtel", "app", "disbursement", "051234567"),
    ],
)
def test_a_refund_scenario_becomes_one_mbongo_rule_for_the_payer(
    clock: Clock,
    rules: FakeFaults,
    phone: str,
    operator: str,
    client: str,
    operation: str,
    number: str | None,
) -> None:
    shop = keys.create_merchant("Shop")
    payment = service.create(shop, 10_000, "order", Scenario.NORMAL, phone=phone)
    service.succeed(payment.id)
    refund = refunds.create(payment.id, 4_000, Scenario.ANSWER_LOST, "requested")
    refund_processing.start(refund)
    clock.run_until_quiet()
    assert rules.added == [
        {
            "operator": operator,
            "fault": "answer_lost",
            "client": client,
            "operation": operation,
            "phone": number,
            "delay_seconds": None,
        }
    ]


PAYER = "242061234567"


@pytest.mark.django_db
@override_settings(MTN_API_USER="mtn-user")
def test_a_new_scenario_drops_the_payers_unused_rules_first(
    clock: Clock, rules: FakeFaults
) -> None:
    rules.held = [
        FaultRule(1, "mtn", "callback_never", 1, "mtn-user", "callback", PAYER),
        FaultRule(2, "mtn", "slow", 1, "mtn-user", "requesttopay", "242069999999"),
        FaultRule(3, "mtn", "slow", 1, "other-app", "requesttopay", PAYER),
        FaultRule(4, "airtel", "slow", 1, "mtn-user", "collection", PAYER),
    ]
    pay("061234567", Scenario.ANSWER_LOST)
    clock.run_until_quiet()
    assert [rule.id for rule in rules.held] == [2, 3, 4]
    assert [rule["fault"] for rule in rules.added] == ["answer_lost"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("phone", "scenario"),
    [("061234567", Scenario.NORMAL)],
)
def test_no_rule_without_a_fault(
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
    ("scenario", "code"), [(Scenario.ANSWER_LOST, 201), ("silent", 422)]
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


def test_the_duplicate_scenario_says_what_mbongo_plays() -> None:
    assert faults.RULES[Scenario.DUPLICATE_CALLBACK].fault == "callback_twice"
    assert Scenario.DUPLICATE_CALLBACK.label == "Calls back twice"
    with translation.override("fr"):
        assert str(WORDS["duplicate_callback"]) == "Prévient deux fois"
