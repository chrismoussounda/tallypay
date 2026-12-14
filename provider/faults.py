import logging
from functools import cache
from typing import NamedTuple

import httpx
from django.conf import settings
from mbongo.testing import Fault, Mbongo, MbongoAdminError
from mbongo.testing import Operator as MbongoOperator

from .models import Provider, Scenario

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

PLAYED = {Scenario.NORMAL, *RULES}


class Target(NamedTuple):
    operator: MbongoOperator
    operation: str


TARGETS = {
    Provider.MTN: Target("mtn", "requesttopay"),
    Provider.AIRTEL: Target("airtel", "collection"),
}


@cache
def mbongo() -> Mbongo:
    return Mbongo(settings.MBONGO_URL, settings.MBONGO_TOKEN)


def client_of(provider: Provider) -> str:
    if provider == Provider.MTN:
        return str(settings.MTN_API_USER)
    return str(settings.AIRTEL_CLIENT_ID)


def number_of(provider: Provider, phone: str) -> str:
    return f"242{phone}" if provider == Provider.MTN else phone


def arrange(provider: str, phone: str, scenario: str) -> None:
    rule = RULES.get(scenario)
    target = TARGETS.get(Provider(provider))
    if rule is None or target is None:
        return
    try:
        mbongo().faults.add(
            target.operator,
            rule.fault,
            client=client_of(Provider(provider)),
            operation="callback" if rule.on_callback else target.operation,
            phone=number_of(Provider(provider), phone),
            delay_seconds=rule.delay_seconds,
        )
    except (MbongoAdminError, httpx.HTTPError) as error:
        log.warning(
            "Mbongo did not take the %s rule for %s: %s", scenario, phone, error
        )
