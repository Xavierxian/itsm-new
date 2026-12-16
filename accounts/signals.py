from django.contrib.auth.models import Permission
from django.db import connections, router
from django.db.models.signals import post_migrate, post_save
from django.dispatch import receiver

from .models import Role


def sync_admin_permissions(using="default", app_label=None):
    permissions = Permission.objects.using(using)
    if app_label:
        permissions = permissions.filter(content_type__app_label=app_label)
    for role in Role.objects.using(using).filter(auto_all_permissions=True):
        missing = list(permissions.exclude(itsm_roles=role).values_list("pk", flat=True))
        if missing:
            role.permissions.add(*missing)


@receiver(post_migrate)
def sync_module_permissions(sender, using, apps=None, **kwargs):
    # Django creates permissions in bulk per app, without firing post_save.
    if not router.allow_migrate_model(using, Role):
        return
    if apps is not None:
        try:
            historical = apps.get_model("accounts", "Role")
        except LookupError:
            return
        if not hasattr(historical, "auto_all_permissions"):
            return
    if Role._meta.db_table in connections[using].introspection.table_names():
        sync_admin_permissions(using, sender.label)


@receiver(post_save, sender=Permission)
def sync_new_permission(instance, created, raw, using, **kwargs):
    if created and not raw and router.allow_migrate_model(using, Role):
        for role in Role.objects.using(using).filter(auto_all_permissions=True):
            role.permissions.add(instance)
