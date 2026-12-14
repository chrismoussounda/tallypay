import logging
import uuid
from functools import cache

from django.conf import settings
from mbongo import Airtel, AirtelError, AirtelNoAnswerError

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
    )


class AirtelBackend:
    def ask(self, order: Order) -> None:
        if order.kind != Kind.CHARGE:
            raise ValueError(f"Airtel does not take {order.kind}")
        reference = str(order.reference)
        try:
            client().collect(
                order.amount, order.details["phone"], reference, id=reference
            )
        except AirtelNoAnswerError as error:
            raise NoAnswer from error
        except AirtelError as error:
            log.warning("Airtel refused %s: %s", reference, error)
            raise NoAnswer from error

    def outcome(self, kind: str, reference: uuid.UUID) -> bool | None:
        try:
            status = client().get_payment(str(reference)).status
        except (AirtelError, AirtelNoAnswerError):
            return None
        return FINAL.get(status)

    def knows(self, kind: str, reference: uuid.UUID) -> bool:
        try:
            client().get_payment(str(reference))
        except (AirtelError, AirtelNoAnswerError):
            return False
        return True


backend = AirtelBackend()
