"""How far the visitor of a demo is, told by what is stored, and where to go next."""

from dataclasses import dataclass
from typing import Any

from django.urls import reverse
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from merchants.models import Demo
from reconciliation import resolving
from reconciliation.models import Discrepancy
from webhooks.models import Delivery


@dataclass(frozen=True)
class Step:
    text: Promise
    who: str  # owner, proposer or approver
    page: str
    query: str
    button: Promise
    sheet: bool = False
    # Posted when the visitor already is who the step needs.
    action: str = ""


STEPS = [
    Step(
        _("As the shop, create a payment and approve it on the payer's phone."),
        "owner",
        "new-payment",
        "",
        _("Create it"),
        sheet=True,
    ),
    Step(
        _(
            "Watch the signed webhook reach the shop. "
            "Switch its server off to see TallyPay try again."
        ),
        "owner",
        "webhooks",
        "",
        _("Open the webhooks"),
    ),
    Step(
        _("Become operator 1, and compare the statement with the books."),
        "proposer",
        "discrepancies",
        "",
        _("Compare as operator 1"),
        action="reconcile",
    ),
    Step(
        _("Propose a solution, then become operator 2 to approve it."),
        "proposer",
        "discrepancies",
        "",
        _("Propose as operator 1"),
    ),
]

ROLES = _(
    "Operator 1 proposes a fix and operator 2 approves it: nobody can move money alone."
)


def steps(demo: Demo) -> dict[str, Any]:
    made = demo.merchant.payments.filter(created_at__gt=demo.created_at)
    found = Discrepancy.objects.filter(
        reference__in=resolving.references_of(demo.merchant)
    )
    did = [
        made.exists(),
        Delivery.objects.filter(
            endpoint__merchant=demo.merchant, status="delivered"
        ).exists(),
        demo.compared_at is not None
        and made.filter(created_at__lt=demo.compared_at).exists(),
        found.filter(status="resolved")
        .exclude(approved_by__in=["", resolving.POLICY])
        .exists(),
    ]
    listed = [
        {
            "number": number,
            "text": step.text,
            "did": one,
            "who": step.who,
            "url": reverse(step.page) + step.query,
            "button": step.button,
            "sheet": step.sheet,
            "action": reverse(step.action) if step.action else "",
        }
        for number, (step, one) in enumerate(zip(STEPS, did, strict=True), start=1)
    ]
    current = next((one for one in listed if not one["did"]), None)
    if current is not None and current["number"] == len(STEPS):
        proposed = found.filter(status=Discrepancy.Status.PROPOSED).first()
        if proposed is not None:
            # Once a fix is proposed, the last step is operator 2's.
            current = {
                **current,
                "who": "approver",
                "button": _("Approve as operator 2"),
                "url": reverse("discrepancy", args=[proposed.id]),
            }
        else:
            opened = found.filter(status=Discrepancy.Status.OPEN).first()
            if opened is not None:
                current = {
                    **current,
                    "url": reverse("discrepancy", args=[opened.id]),
                }
    return {
        "steps": listed,
        "count": len(STEPS),
        "all": current is None,
        "current": current,
        "next": current["text"] if current else None,
        "roles": ROLES,
    }
