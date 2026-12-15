from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.utils import timezone


def drop(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Task = apps.get_model("tasks", "Task")
    Payment = apps.get_model("payments", "Payment")
    Refund = apps.get_model("refunds", "Refund")
    Discrepancy = apps.get_model("reconciliation", "Discrepancy")
    simulated = Payment.objects.filter(provider="simulator").values("id")
    subjects = {
        "process_payment": simulated,
        "process_refund": Refund.objects.filter(payment__in=simulated).values("id"),
        "return_money": Discrepancy.objects.filter(reference__in=simulated).values(
            "id"
        ),
    }
    waiting = Task.objects.filter(done_at=None)
    now = timezone.now()
    waiting.filter(kind="provider_callback").update(done_at=now)
    for kind, ids in subjects.items():
        waiting.filter(kind=kind, subject__in=ids).update(done_at=now)


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0001_initial"),
        ("payments", "0008_alter_payment_provider"),
        ("refunds", "0004_alter_refund_scenario"),
        ("reconciliation", "0002_operators"),
    ]

    operations = [migrations.RunPython(drop, migrations.RunPython.noop)]
