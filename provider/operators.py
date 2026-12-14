from . import mtn, simulator
from .backends import Backend
from .models import Provider

BACKENDS: dict[Provider, Backend] = {
    Provider.SIMULATOR: simulator.backend,
    Provider.MTN: mtn.backend,
}


def backend(provider: str) -> Backend:
    return BACKENDS[Provider(provider)]
