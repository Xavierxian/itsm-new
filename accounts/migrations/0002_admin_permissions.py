from django.db import migrations, models


def mark_admin(apps, schema_editor):
    Role = apps.get_model("accounts", "Role")
    Role.objects.using(schema_editor.connection.alias).filter(name="管理员").update(auto_all_permissions=True)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0001_initial")]
    operations = [
        migrations.AddField(
            model_name="role", name="auto_all_permissions",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(mark_admin, migrations.RunPython.noop),
    ]
