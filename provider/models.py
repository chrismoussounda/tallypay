from django.db import models


class Scenario(models.TextChoices):
    NORMAL = "normal", "Accepts, then calls back"
    SLOW = "slow", "Takes a minute to decide"
    REQUEST_LOST = "request_lost", "Never gets the first request"
    ANSWER_LOST = "answer_lost", "Gets the request, but its answer is lost"
    DUPLICATE_CALLBACK = "duplicate_callback", "Calls back three times"
    NO_CALLBACK = "no_callback", "Never calls back"


class Provider(models.TextChoices):
    MTN = "mtn", "MTN"
    AIRTEL = "airtel"


def operator_of(phone: str) -> Provider:
    if phone.startswith("06"):
        return Provider.MTN
    if phone.startswith(("04", "05")):
        return Provider.AIRTEL
    raise ValueError(f"No operator serves {phone}")


class Kind(models.TextChoices):
    CHARGE = "charge"
    REFUND = "refund"
    # Money that should not have been taken, given back.
    RETURN = "return"
