"""What only the visitor of a demo can do."""

import posixpath
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth import login
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from accounts.models import User
from merchants.models import Demo
from reconciliation import matching

from .core import demo_page, user_of

BACKEND = "django.contrib.auth.backends.ModelBackend"
WHO = {"owner", "proposer", "approver"}


def enter(request: HttpRequest, user: User) -> None:
    """Without a password, which nobody in a demo has."""
    assert user.demo is not None  # noqa: S101
    login(request, user, backend=BACKEND)
    # Kept while the demo is open, as it is the only way back into it.
    request.session.set_expiry(user.demo.closes_at)


@demo_page
@require_POST
def become(request: HttpRequest) -> HttpResponse:
    who = request.POST.get("who", "")
    if who not in WHO:
        raise Http404
    person = get_object_or_404(
        User,
        demo=user_of(request).demo,
        is_active=True,
        email__startswith=f"{who}-",
    )
    enter(request, person)
    # The guide sends the visitor straight to the page of its step.
    going = request.POST.get("next", "")
    # Checked once the dots are resolved, as the browser will:
    # /app/../admin/ is /admin/.
    path = posixpath.normpath(urlsplit(going).path)
    if path.startswith("/app/") and url_has_allowed_host_and_scheme(
        going, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(going)
    return redirect("start")


@demo_page
@require_POST
def reconcile(request: HttpRequest) -> HttpResponse:
    demo = _demo(request)
    matching.run(demo.merchant)
    demo.compared_at = timezone.now()
    demo.save(update_fields=["compared_at"])
    messages.success(request, _("The statement was compared with the books."))
    return redirect("start")


@demo_page
@require_POST
def switch_inbox(request: HttpRequest) -> HttpResponse:
    demo = _demo(request)
    demo.inbox_works = request.POST.get("works") == "1"
    demo.save(update_fields=["inbox_works"])
    return redirect("webhooks")


def _demo(request: HttpRequest) -> Demo:
    demo = user_of(request).demo
    assert demo is not None  # noqa: S101
    return demo
