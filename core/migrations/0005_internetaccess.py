from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0004_arp_permission")]

    operations = [
        migrations.CreateModel(
            name="InternetAccess",
            fields=[("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID"))],
            options={
                "verbose_name": "上网管理",
                "managed": False,
                "default_permissions": ("view",),
            },
        ),
    ]
