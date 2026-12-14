import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol


class NoAnswer(Exception):
    pass


@dataclass(frozen=True)
class Order:
    kind: str
    reference: uuid.UUID
    amount: int
    details: Mapping[str, str] = field(default_factory=dict)


class Backend(Protocol):
    def ask(self, order: Order) -> None: ...

    def outcome(self, kind: str, reference: uuid.UUID) -> bool | None: ...

    def knows(self, kind: str, reference: uuid.UUID) -> bool: ...


Callback = Callable[[uuid.UUID, bool], None]
_callbacks: dict[str, Callback] = {}


def on_callback(kind: str) -> Callable[[Callback], Callback]:
    def register(callback: Callback) -> Callback:
        _callbacks[kind] = callback
        return callback

    return register


def called_back(kind: str, reference: uuid.UUID, paid: bool) -> None:
    _callbacks[kind](reference, paid)
