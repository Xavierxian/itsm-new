from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("logs", "0005_alter_applogindex_trace_id_alter_loginlog_ip_address_and_more"),
    ]

    operations = [
        # Python default only. Preserve existing event statuses and the database table.
        migrations.SeparateDatabaseAndState(state_operations=[
            migrations.AlterField(
                model_name="securityeventlog",
                name="status",
                field=models.CharField(
                    choices=[("open", "待处理"), ("in_progress", "处理中"), ("resolved", "已关闭")],
                    default="open",
                    max_length=20,
                    verbose_name="处理状态",
                ),
            ),
        ]),
    ]
