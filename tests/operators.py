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

from provider import airtel, mtn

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
def momo(monkeypatch: pytest.MonkeyPatch) -> FakeMtn:
    fake = FakeMtn()
    monkeypatch.setattr(mtn, "collection", lambda: fake)
    monkeypatch.setattr(mtn, "disbursement", lambda: fake)
    return fake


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
