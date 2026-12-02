from django.db import migrations

from content.achievement_catalog import sync_catalog


def seed(apps, schema_editor):
    # Sports may not exist yet on a fresh database (they are seeded by
    # `manage.py seed_sports`); `manage.py sync_achievements` links them later.
    sync_catalog(apps.get_model('content', 'Achievement'), apps.get_model('tournaments', 'Sport'))


class Migration(migrations.Migration):

    dependencies = [
        ('content', '0009_alter_achievement_options_achievement_sort_order_and_more'),
        ('tournaments', '0027_highlightimage'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
