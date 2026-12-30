"""``zebra_llm_spend.user_id``: whose goal an LLM call was for (#242)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0040_projects"),
    ]

    operations = [
        migrations.AddField(
            model_name="llmspendmodel",
            name="user_id",
            field=models.IntegerField(
                blank=True,
                db_index=True,
                help_text="The goal's owner (#242); null: nobody's",
                null=True,
            ),
        ),
    ]
