import copy
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import Model, Q, QuerySet
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import Resolver404, resolve, reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache

from accounts.models import Action, User
from limits.service import Limit, TooMany
from merchants.models import Merchant

View = Callable[..., HttpResponse]
PAGE = 20
# So that a demo cannot fill the database.
DEMO_LIMIT = Limit(per_second=1 / 120, burst=100)
DEMO_USED_UP = _("The demo has reached its limit for today.")


def is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def go(request: HttpRequest, name: str, *args: Any) -> HttpResponse:
    """To another page, whether the form was in a sheet or on a page of its own."""
    url = reverse(name, args=args)
    if not is_htmx(request):
        return redirect(url)
    response = HttpResponse(status=204)
    response["HX-Redirect"] = url
    return response


def done(request: HttpRequest, text: str, name: str, *args: Any) -> HttpResponse:
    messages.success(request, text)
    return go(request, name, *args)


def _guard(allows: Callable[[User], bool]) -> Callable[[View], View]:
    def decorate(view: View) -> View:
        @never_cache
        @wraps(view)
        def guarded(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            if not request.user.is_authenticated:
                if is_htmx(request):
                    return go(request, "sign-in")
                return redirect_to_login(request.get_full_path())
            if not allows(user_of(request)):
                raise PermissionDenied
            demo = user_of(request).demo_id
            if demo and request.method == "POST":
                try:
                    DEMO_LIMIT.take(f"demo {demo}")
                except TooMany:
                    return render(request, "429.html", status=429)
            return view(request, *args, **kwargs)

        return guarded

    return decorate


merchant_page = _guard(lambda user: user.merchant_id is not None)
owner_page = _guard(lambda user: user.role == User.Role.OWNER)
refunds_page = _guard(lambda user: user.can_refund)
developer_page = _guard(lambda user: user.can_develop)
operator_page = _guard(lambda user: user.is_operator)
demo_page = _guard(lambda user: user.demo_id is not None)
any_page = _guard(lambda user: True)


def user_of(request: HttpRequest) -> User:
    assert isinstance(request.user, User)  # noqa: S101
    return request.user


def merchant_of(request: HttpRequest) -> Merchant:
    merchant = user_of(request).merchant
    if merchant is None:
        raise PermissionDenied
    return merchant


def sheet(
    request: HttpRequest, template: str, context: dict[str, Any], status: int = 200
) -> HttpResponse:
    """A form in a sheet, or on a page of its own without JavaScript."""
    if is_htmx(request):
        return render(request, template, context, status=status)
    if request.method == "GET":
        behind = _behind(request, render_to_string(template, context, request))
        if behind is not None:
            return behind
    context = context | {"sheet": template}
    return render(request, "dashboard/sheet_page.html", context, status=status)


def _behind(request: HttpRequest, body: str) -> HttpResponse | None:
    path = request.path
    while path := path.rsplit("/", 1)[0]:
        try:
            found = resolve(path)
        except Resolver404:
            continue
        page = copy.copy(request)
        page.path = page.path_info = path
        page.GET = QueryDict()
        page.META = request.META | {"tallypay_sheet": body, "tallypay_behind": path}
        response: HttpResponse = found.func(page, *found.args, **found.kwargs)
        return response if response.status_code == 200 else None
    return None


def record(request: HttpRequest, what: str, subject: object) -> None:
    Action.objects.create(user=user_of(request), what=what, subject=str(subject)[:80])


def page_of[M: Model](
    request: HttpRequest, found: "QuerySet[M]"
) -> tuple[list[M], M | None]:
    """Newest first, and the last one when there is more."""
    after = request.GET.get("after", "")
    if after:
        try:
            last: Any = get_object_or_404(found, id=uuid.UUID(after))
        except ValueError:
            last = None
        if last is not None:
            found = found.filter(
                Q(created_at__lt=last.created_at)
                | Q(created_at=last.created_at, id__lt=last.id)
            )
    page = list(found.order_by("-created_at", "-id")[: PAGE + 1])
    return page[:PAGE], page[PAGE - 1] if len(page) > PAGE else None


def rows(request: HttpRequest, template: str, context: dict[str, Any]) -> HttpResponse:
    """The whole page, or only the rows that follow."""
    part = "#more" if is_htmx(request) and request.GET.get("after") else ""
    return render(request, template + part, context)
