import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assets', '0005_alter_virtualmachine_table'),
    ]

    operations = [
        migrations.CreateModel(
            name='ServiceInventoryJob',
            fields=[
                ('id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('kind', models.CharField(db_index=True, max_length=16)),
                ('operator', models.CharField(max_length=150)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('completed_at', models.DateTimeField(null=True)),
                ('total_hosts', models.PositiveIntegerField()),
                ('interrupted', models.BooleanField(default=False)),
            ],
            options={
                'verbose_name': '服务资产扫描',
                'ordering': ['-created_at'],
                'default_permissions': ('view', 'change'),
            },
        ),
        migrations.CreateModel(
            name='ServiceInventoryResult',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('asset_id', models.PositiveIntegerField()),
                ('successful', models.BooleanField()),
                ('payload', models.JSONField()),
                ('counts', models.JSONField(default=dict)),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='results', to='assets.serviceinventoryjob')),
            ],
            options={
                'ordering': ['asset_id'],
                'default_permissions': (),
                'unique_together': {('job', 'asset_id')},
            },
        ),
    ]
