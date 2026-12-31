"""Give subflows and LLM spend the user of the goal they belong to (#242).

Only where the root process proves it. A row whose root has no user, or whose process is
gone, keeps no user and is seen by the Zebra's owner alone: nothing is guessed, and nothing
that already has a user changes.
"""

from django.db import migrations

BATCH = 500


def _batches(ids):
    for start in range(0, len(ids), BATCH):
        yield ids[start : start + BATCH]


def backfill(apps, schema_editor):
    Process = apps.get_model("api", "ProcessInstanceModel")
    Spend = apps.get_model("api", "LLMSpendModel")
    rows = {
        pid: (parent, user_id)
        for pid, parent, user_id in Process.objects.values_list(
            "id", "parent_process_id", "user_id"
        )
    }

    def owner(pid):
        """The root's user; None when it has none or the chain is broken or circular."""
        seen = set()
        while pid in rows and pid not in seen:
            seen.add(pid)
            parent, user_id = rows[pid]
            if not parent:
                return user_id
            pid = parent
        return None

    owned: dict[int, list[str]] = {}
    for pid in rows:
        user_id = owner(pid)
        if user_id is not None:
            owned.setdefault(user_id, []).append(pid)
    for user_id, ids in owned.items():
        for batch in _batches(ids):
            Process.objects.filter(id__in=batch, user_id__isnull=True).update(user_id=user_id)
            Spend.objects.filter(process_id__in=batch, user_id__isnull=True).update(user_id=user_id)


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0041_llm_spend_user"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
