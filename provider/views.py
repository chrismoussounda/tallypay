import uuid

from django.conf import settings
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
)
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from mbongo import parse_airtel_callback

from . import airtel, backends, mtn
from .models import Kind


@csrf_exempt
@require_http_methods(["PUT", "POST"])
def mtn_callback(request: HttpRequest, kind: str, reference: uuid.UUID) -> HttpResponse:
    if kind not in Kind.values:
        raise Http404
    paid = mtn.backend.outcome(kind, reference)
    if paid is not None:
        backends.called_back(kind, reference, paid)
    return HttpResponse()


@csrf_exempt
@require_POST
def airtel_callback(request: HttpRequest) -> HttpResponse:
    try:
        sent = parse_airtel_callback(request.body, settings.AIRTEL_CALLBACK_KEY)
        reference = uuid.UUID(sent.id)
    except ValueError:
        return HttpResponseBadRequest()
    paid = airtel.backend.outcome(Kind.CHARGE, reference)
    if paid is not None:
        backends.called_back(Kind.CHARGE, reference, paid)
    return HttpResponse()
