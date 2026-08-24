import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import migrations


VM_NAMESPACE = "assets.VirtualMachine"
VM_PASSWORD_FIELD = "boot_password"
MASKED_SECRET_PLACEHOLDER = "[ENCRYPTED]"


def _fernet():
    configured_key = str(getattr(settings, "FIELD_ENCRYPTION_KEY", "") or "").strip()
    if configured_key:
        return Fernet(configured_key.encode("utf-8"))
    digest = hashlib.sha256(str(settings.SECRET_KEY).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _decrypt(ciphertext):
    value = str(ciphertext or "").strip()
    if not value:
        return ""
    if not value.startswith("enc:"):
        return value
    try:
        return _fernet().decrypt(value[4:].encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def migrate_vm_passwords_to_assets(apps, schema_editor):
    table_names = set(schema_editor.connection.introspection.table_names())
    if "assets" not in table_names:
        return

    EncryptedSecret = apps.get_model("core", "EncryptedSecret")
    quoted_table = schema_editor.quote_name("assets")
    quoted_pk = schema_editor.quote_name("id")
    quoted_password = schema_editor.quote_name("开机密码")

    secrets = EncryptedSecret.objects.filter(
        namespace=VM_NAMESPACE,
        field_name=VM_PASSWORD_FIELD,
    ).iterator(chunk_size=500)
    with schema_editor.connection.cursor() as cursor:
        for secret in secrets:
            plaintext = _decrypt(secret.ciphertext)
            if not plaintext:
                continue
            cursor.execute(
                f"UPDATE {quoted_table} SET {quoted_password} = %s "
                f"WHERE {quoted_pk} = %s AND {quoted_password} = %s",
                [plaintext, secret.object_id, MASKED_SECRET_PLACEHOLDER],
            )
            if cursor.rowcount:
                secret.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("assets", "0005_alter_virtualmachine_table"),
        ("core", "0002_encryptedsecret"),
    ]

    operations = [
        migrations.RunPython(
            migrate_vm_passwords_to_assets,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
