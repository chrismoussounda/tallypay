import logging
from functools import cache
from typing import NamedTuple

import httpx
from django.conf import settings
from mbongo.testing import Fault, Mbongo, MbongoAdminError, Wallet

from .models import Kind, Provider, Scenario

log = logging.getLogger(__name__)


class Rule(NamedTuple):
    fault: Fault
    on_callback: bool = False
    delay_seconds: float | None = None


RULES: dict[str, Rule] = {
    Scenario.SLOW: Rule("slow", delay_seconds=60),
    Scenario.REQUEST_LOST: Rule("maintenance"),
    Scenario.ANSWER_LOST: Rule("answer_lost"),
    Scenario.DUPLICATE_CALLBACK: Rule("callback_twice", on_callback=True),
    Scenario.NO_CALLBACK: Rule("callback_never", on_callback=True),
}


WALLETS: dict[Provider, Wallet] = {Provider.MTN: "mtn", Provider.AIRTEL: "airtel"}

OPERATIONS: dict[tuple[str, Kind], str] = {
    (Provider.MTN, Kind.CHARGE): "requesttopay",
    (Provider.MTN, Kind.REFUND): "refund",
    (Provider.AIRTEL, Kind.CHARGE): "collection",
    (Provider.AIRTEL, Kind.REFUND): "disbursement",
}


@cache
def mbongo() -> Mbongo:
    return Mbongo(settings.MBONGO_URL, settings.MBONGO_TOKEN)


def client_of(provider: Provider, kind: Kind) -> str:
    if provider == Provider.MTN and kind == Kind.REFUND:
        return str(settings.MTN_DISBURSEMENT_API_USER)
    if provider == Provider.MTN:
        return str(settings.MTN_API_USER)
    return str(settings.AIRTEL_CLIENT_ID)


def number_of(provider: Provider, phone: str) -> str:
    return f"242{phone}" if provider == Provider.MTN else phone


def _phone_of(provider: Provider, kind: Kind, phone: str) -> str | None:
    # An MTN refund names only the payment it pays back, and Mbongo matches a call
    # without a number only to rules without one.
    if provider == Provider.MTN and kind == Kind.REFUND:
        return None
    return number_of(provider, phone)


def arrange(provider: str, phone: str, scenario: str, kind: Kind = Kind.CHARGE) -> None:
    rule = RULES.get(scenario)
    operation = OPERATIONS.get((provider, kind))
    if rule is None or operation is None:
        return
    wallet = WALLETS[Provider(provider)]
    client = client_of(Provider(provider), kind)
    number = _phone_of(Provider(provider), kind, phone)
    try:
        rules = mbongo().faults
        # A rule an earlier payment never used up would otherwise play first.
        for left in rules.list():
            if (left.operator, left.client, left.phone) == (wallet, client, number):
                rules.remove(left.id)
        rules.add(
            wallet,
            rule.fault,
            client=client,
            operation="callback" if rule.on_callback else operation,
            phone=number,
            delay_seconds=rule.delay_seconds,
        )
    except (MbongoAdminError, httpx.HTTPError) as error:
        log.warning(
            "Mbongo did not take the %s rule for %s: %s", scenario, phone, error
        )
