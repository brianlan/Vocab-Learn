from django.conf import settings
from django.db import migrations, models


def delete_generic_cards(apps, schema_editor):
    """The user authorized deleting every legacy Generic card with its cascaded presentations,
    attempts, scored reviews, generation jobs and staged recordings (issue #43). Vocabulary
    cards, example pairs, speech clips, illustrations, identities, progress and scored history
    are preserved."""
    alias = schema_editor.connection.alias
    Card = apps.get_model("learning", "Card")
    Attempt = apps.get_model("learning", "Attempt")
    names = set(Attempt.objects.using(alias).filter(presentation__card__kind="generic")
                .exclude(audio_name="").values_list("audio_name", flat=True))
    for name in names:
        (settings.AUDIO_DIR / name).unlink(missing_ok=True)
    Card.objects.using(alias).filter(kind="generic").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("learning", "0015_exampleillustration"),
    ]

    operations = [
        migrations.RunPython(delete_generic_cards, migrations.RunPython.noop),
        migrations.RemoveField(model_name="card", name="kind"),
        migrations.RemoveField(model_name="card", name="question"),
        migrations.RemoveField(model_name="card", name="answer"),
        migrations.AlterField(model_name="card", name="ready", field=models.BooleanField(default=False)),
    ]
