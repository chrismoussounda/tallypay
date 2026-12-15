from collections.abc import Iterator
from typing import Any

import pytest
from django.utils import timezone
from mbongo import (
    AirtelError,
    AirtelNoAnswerError,
    AirtelStatus,
    MtnDuplicateError,
    MtnError,
    MtnNoAnswerError,
    MtnStatus,
)
from mbongo._core import Answer
from mbongo.testing import MbongoAdminError, PhoneLink

from provider import airtel, faults, mtn

from .clock import Clock

PHONE = "061234567"


class FakeMtn:
    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.statuses: dict[str, str] = {}
        self.outcomes: dict[str, str] = {}
        self.amounts: dict[str, int] = {}
        self.default = "PENDING"
        self.silent = 0
        self.refusing = 0
        self.unreachable = False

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
        if self.refusing:
            raise MtnError(Answer(self.refusing, {}, ""), "request to pay")
        self.amounts.setdefault(reference, asked["amount"])
        self.statuses[reference] = self.outcomes.get(reference, self.default)
        if self.silent:
            self.silent -= 1
            raise MtnNoAnswerError(reference)
        return str(reference)

    def get_status(self, *path: str) -> MtnStatus:
        reference_id = path[-1]
        if self.unreachable:
            raise MtnNoAnswerError(reference_id)
        if reference_id not in self.statuses:
            raise MtnError(Answer(404, {}, ""), "request to pay status")
        status: Any = self.statuses[reference_id]
        amount = str(self.amounts.get(reference_id, ""))
        return MtnStatus(reference_id, status, amount, "XAF")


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


@pytest.fixture(autouse=True)
def momo(monkeypatch: pytest.MonkeyPatch) -> FakeMtn:
    fake = FakeMtn()
    monkeypatch.setattr(mtn, "collection", lambda: fake)
    monkeypatch.setattr(mtn, "disbursement", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def money(monkeypatch: pytest.MonkeyPatch) -> FakeAirtel:
    fake = FakeAirtel()
    monkeypatch.setattr(airtel, "client", lambda: fake)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", clock)
    yield clock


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


@pytest.fixture(autouse=True)
def mbongo(monkeypatch: pytest.MonkeyPatch) -> FakeMbongo:
    fake = FakeMbongo()
    monkeypatch.setattr(faults, "mbongo", lambda: fake)
    return fake
