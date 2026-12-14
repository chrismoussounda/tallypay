import logging
import uuid
from functools import cache

from django.conf import settings
from mbongo import (
    Mtn,
    MtnCollection,
    MtnDuplicateError,
    MtnError,
    MtnKeys,
    MtnNoAnswerError,
)

from .backends import NoAnswer, Order
from .models import Kind

log = logging.getLogger(__name__)

FINAL = {"SUCCESSFUL": True, "FAILED": False}


@cache
def collection() -> MtnCollection:
    keys = MtnKeys(
        settings.MTN_SUBSCRIPTION_KEY, settings.MTN_API_USER, settings.MTN_API_KEY
    )
    return Mtn("mock", base_url=settings.MBONGO_URL, collection=keys).collection


def callback_url(kind: str, reference: uuid.UUID) -> str:
    return f"{settings.PUBLIC_URL}/callbacks/mtn/{kind}/{reference}"


class MtnBackend:
    def ask(self, order: Order) -> None:
        if order.kind != Kind.CHARGE:
            raise ValueError(f"MTN does not take {order.kind} yet")
        reference = str(order.reference)
        try:
            collection().request_to_pay(
                order.amount,
                f"242{order.details['phone']}",
                reference,
                reference_id=reference,
                callback_url=callback_url(order.kind, order.reference),
            )
        except MtnDuplicateError:
            return
        except MtnNoAnswerError as error:
            raise NoAnswer from error
        except MtnError as error:
            log.warning("MTN refused %s: %s", reference, error)
            raise NoAnswer from error

    def outcome(self, kind: str, reference: uuid.UUID) -> bool | None:
        try:
            status = collection().get_status(str(reference)).status
        except (MtnError, MtnNoAnswerError):
            return None
        return FINAL.get(status)

    def knows(self, kind: str, reference: uuid.UUID) -> bool:
        try:
            collection().get_status(str(reference))
        except (MtnError, MtnNoAnswerError):
            return False
        return True


backend = MtnBackend()
