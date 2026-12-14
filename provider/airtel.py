import logging
import uuid
from functools import cache

from django.conf import settings
from mbongo import Airtel, AirtelError, AirtelNoAnswerError, AirtelStatus

from .backends import NoAnswer, Order
from .models import Kind

log = logging.getLogger(__name__)

FINAL = {"TS": True, "TF": False, "TE": False}


@cache
def client() -> Airtel:
    return Airtel(
        "mock",
        base_url=settings.MBONGO_URL,
        client_id=settings.AIRTEL_CLIENT_ID,
        client_secret=settings.AIRTEL_CLIENT_SECRET,
        pin=settings.AIRTEL_PIN or None,
    )


def _send(order: Order) -> None:
    reference = str(order.reference)
    phone = order.details["phone"]
    if order.kind == Kind.CHARGE:
        client().collect(order.amount, phone, reference, id=reference)
    elif order.kind in (Kind.REFUND, Kind.RETURN):
        client().disburse(order.amount, phone, reference, id=reference)
    else:
        raise ValueError(f"Airtel does not take {order.kind}")


def _status(kind: str, reference: uuid.UUID) -> AirtelStatus:
    if kind in (Kind.REFUND, Kind.RETURN):
        return client().get_disbursement(str(reference))
    return client().get_payment(str(reference))


class AirtelBackend:
    def ask(self, order: Order) -> None:
        try:
            _send(order)
        except AirtelNoAnswerError as error:
            raise NoAnswer from error
        except AirtelError as error:
            log.warning("Airtel refused %s: %s", order.reference, error)
            raise NoAnswer from error

    def outcome(self, kind: str, reference: uuid.UUID) -> bool | None:
        try:
            status = _status(kind, reference).status
        except (AirtelError, AirtelNoAnswerError):
            return None
        return FINAL.get(status)

    def knows(self, kind: str, reference: uuid.UUID) -> bool:
        try:
            _status(kind, reference)
        except (AirtelError, AirtelNoAnswerError):
            return False
        return True


backend = AirtelBackend()
