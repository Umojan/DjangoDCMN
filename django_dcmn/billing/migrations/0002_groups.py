"""The three panel groups (DESIGN §6.4), empty. Permissions are not looked up: they do not exist on a first deploy."""

from django.db import migrations

GROUPS = ('billing_panel', 'billing_manager', 'billing_owner')


def create_groups(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    for name in GROUPS:
        Group.objects.using(schema_editor.connection.alias).get_or_create(name=name)


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0001_initial'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(create_groups, migrations.RunPython.noop),   # a rollback keeps groups that have members
    ]
