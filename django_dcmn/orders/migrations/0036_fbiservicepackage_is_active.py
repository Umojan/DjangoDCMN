from django.db import migrations, models


def hide_state_level(apps, schema_editor):
    """The state apostille is no longer sold for the FBI report. The row stays: the old orders point to it."""
    apps.get_model('orders', 'FbiServicePackage').objects.filter(code='state_level').update(is_active=False)


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0035_application'),
    ]

    operations = [
        migrations.AddField(
            model_name='fbiservicepackage',
            name='is_active',
            field=models.BooleanField(
                default=True,
                help_text='Off = not offered on the site. Turn a package off, do not delete it: '
                          'its orders are deleted with it.',
            ),
        ),
        migrations.RunPython(hide_state_level, migrations.RunPython.noop),
    ]
