import logging
import uuid
from functools import cache

from django.conf import settings
from mbongo import (
    Mtn,
    MtnCollection,
    MtnDisbursement,
    MtnDuplicateError,
    MtnError,
    MtnKeys,
    MtnNoAnswerError,
    MtnStatus,
)

from .backends import NoAnswer, Order, Refused, Seen, refused
from .models import Kind

log = logging.getLogger(__name__)

FINAL = {"SUCCESSFUL": True, "FAILED": False}


@cache
def collection() -> MtnCollection:
    keys = MtnKeys(
        settings.MTN_SUBSCRIPTION_KEY, settings.MTN_API_USER, settings.MTN_API_KEY
    )
    return Mtn("mock", base_url=settings.MBONGO_URL, collection=keys).collection


@cache
def disbursement() -> MtnDisbursement:
    keys = MtnKeys(
        settings.MTN_DISBURSEMENT_SUBSCRIPTION_KEY,
        settings.MTN_DISBURSEMENT_API_USER,
        settings.MTN_DISBURSEMENT_API_KEY,
    )
    return Mtn("mock", base_url=settings.MBONGO_URL, disbursement=keys).disbursement


def callback_url(kind: str, reference: uuid.UUID) -> str:
    return f"{settings.PUBLIC_URL}/callbacks/mtn/{kind}/{reference}"


def _send(order: Order) -> None:
    reference = str(order.reference)
    url = callback_url(order.kind, order.reference)
    if order.kind == Kind.CHARGE:
        collection().request_to_pay(
            order.amount,
            f"242{order.details['phone']}",
            reference,
            reference_id=reference,
            callback_url=url,
        )
    elif order.kind in (Kind.REFUND, Kind.RETURN):
        disbursement().refund(
            order.amount,
            order.details["payment"],
            reference,
            reference_id=reference,
            callback_url=url,
        )
    else:
        raise ValueError(f"MTN does not take {order.kind}")


def _status(kind: str, reference: uuid.UUID) -> MtnStatus:
    if kind in (Kind.REFUND, Kind.RETURN):
        return disbursement().get_status("refund", str(reference))
    return collection().get_status(str(reference))


class MtnBackend:
    def ask(self, order: Order) -> None:
        try:
            _send(order)
        except MtnDuplicateError:
            return
        except MtnNoAnswerError as error:
            raise NoAnswer from error
        except MtnError as error:
            log.warning("MTN refused %s: %s", order.reference, error)
            if refused(error.status, error.outcome_unknown):
                raise Refused from error
            raise NoAnswer from error

    def outcome(self, kind: str, reference: uuid.UUID) -> bool | None:
        try:
            return self.seen(kind, reference).done
        except NoAnswer:
            return None

    def seen(self, kind: str, reference: uuid.UUID) -> Seen:
        try:
            status = _status(kind, reference)
        except MtnNoAnswerError as error:
            raise NoAnswer from error
        except MtnError as error:
            if error.status == 404:
                return Seen(False)
            raise NoAnswer from error
        done = FINAL.get(status.status)
        amount = int(status.amount) if done and status.amount.isdigit() else None
        return Seen(done, amount)

    def knows(self, kind: str, reference: uuid.UUID) -> bool:
        try:
            _status(kind, reference)
        except (MtnError, MtnNoAnswerError):
            return False
        return True


backend = MtnBackend()
