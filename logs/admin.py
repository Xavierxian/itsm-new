from django.contrib import admin

from logs.models import AppLogIndex, LoginLog, OperationAuditLog, ResourceChangeLog, SecurityEventLog, TaskExecutionLog


class ReadOnlyLogAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register([LoginLog, OperationAuditLog, AppLogIndex, TaskExecutionLog, ResourceChangeLog], ReadOnlyLogAdmin)


@admin.register(SecurityEventLog)
class SecurityEventAdmin(ReadOnlyLogAdmin):
    list_display = ("occurred_at", "event_type", "severity", "username", "status")
    list_filter = ("status", "severity")
    readonly_fields = [field.name for field in SecurityEventLog._meta.fields if field.name != "status"]

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm("logs.change_securityeventlog")

    def save_model(self, request, obj, form, change):
        from logs.utils import log_resource_change
        previous = form.initial["status"]
        super().save_model(request, obj, form, change)
        if previous != obj.status:
            log_resource_change(obj, "updated", {"status": previous}, {"status": obj.status}, ["status"])
