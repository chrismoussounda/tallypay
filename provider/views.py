import uuid

from django.http import Http404, HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import backends, mtn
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
