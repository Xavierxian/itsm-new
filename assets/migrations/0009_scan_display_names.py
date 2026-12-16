from django.db import migrations


def rename_permissions(apps, schema_editor):
    permissions = apps.get_model("auth", "Permission").objects.using(schema_editor.connection.alias)
    jobs = permissions.filter(content_type__app_label="assets", content_type__model="serviceinventoryjob")
    for action in ("view", "change"):
        jobs.filter(codename=f"{action}_serviceinventoryjob").update(name=f"Can {action} 服务扫描")


class Migration(migrations.Migration):
    dependencies = [
        ("assets", "0008_inventory_key_algorithm"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [
        migrations.AlterModelOptions(name="serviceinventoryjob", options={
            "verbose_name": "服务扫描", "ordering": ["-created_at"], "default_permissions": ("view", "change"),
        }),
        migrations.AlterModelOptions(name="serviceinventoryresult", options={
            "verbose_name": "服务扫描结果", "ordering": ["asset_id"], "default_permissions": (),
        }),
        migrations.AlterModelOptions(name="inventoryhostkey", options={
            "verbose_name": "服务扫描主机指纹", "default_permissions": (),
        }),
        migrations.RunPython(rename_permissions, migrations.RunPython.noop),
    ]
