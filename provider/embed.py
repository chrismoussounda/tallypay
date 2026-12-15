import logging

import httpx
from mbongo.testing import MbongoAdminError

from . import faults
from .models import Provider

log = logging.getLogger(__name__)


def phone_link(provider: str, phone: str, origin: str) -> str | None:
    wallet = faults.WALLETS.get(Provider(provider))
    if wallet is None:
        return None
    number = faults.number_of(Provider(provider), phone)
    try:
        return faults.mbongo().phone_link(wallet, number, origin).url
    except (MbongoAdminError, httpx.HTTPError) as error:
        log.warning("Mbongo gave no phone link for %s: %s", phone, error)
        return None
