import logging

import httpx
from mbongo.testing import MbongoAdminError

from . import faults
from .models import Provider

log = logging.getLogger(__name__)


def phone_link(provider: str, phone: str, origin: str) -> str | None:
    target = faults.TARGETS.get(Provider(provider))
    if target is None:
        return None
    number = faults.number_of(Provider(provider), phone)
    try:
        return faults.mbongo().phone_link(target.operator, number, origin).url
    except (MbongoAdminError, httpx.HTTPError) as error:
        log.warning("Mbongo gave no phone link for %s: %s", phone, error)
        return None
