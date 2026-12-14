from . import airtel, mtn, simulator
from .backends import Backend
from .models import Provider

BACKENDS: dict[Provider, Backend] = {
    Provider.SIMULATOR: simulator.backend,
    Provider.MTN: mtn.backend,
    Provider.AIRTEL: airtel.backend,
}


def backend(provider: str) -> Backend:
    return BACKENDS[Provider(provider)]
