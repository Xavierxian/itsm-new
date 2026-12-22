"""Optional, operator-approved local Xshell public host keys. Never read session credentials."""
import base64
import os
from collections import Counter
from ipaddress import IPv4Address
from pathlib import Path

import paramiko
from django.db import transaction

from assets.models import InventoryHostKey
from logs.utils import log_resource_change, log_security_event


def history_dir():
    return Path.home() / "Documents" / "NetSarang Computer" / "8" / "SECSH" / "HostKeys"


def available(user):
    return (user.has_perm("assets.change_virtualmachine") and
            not os.getenv("ITSM_INVENTORY_KNOWN_HOSTS", "").strip() and history_dir().is_dir())


def read_public_key(path):
    if path.is_symlink() or path.stat().st_size > 16384:
        raise ValueError("Invalid host key file")
    lines = path.read_text("ascii").strip().splitlines()
    if not lines or lines[0] != "---- BEGIN SSH2 PUBLIC KEY ----" or lines[-1] != "---- END SSH2 PUBLIC KEY ----":
        raise ValueError("Invalid host key format")
    raw = base64.b64decode("".join(lines[1:-1]), validate=True)
    key = paramiko.PKey.from_type_string(paramiko.Message(raw).get_text(), raw)
    if key.asbytes() != raw:
        raise ValueError("Invalid host key")
    return key


def unique_keys(*, details=False):
    algorithms = {}
    duplicates = set()
    keys = {}
    for path in history_dir().glob("key_*.pub"):
        try:
            key = read_public_key(path)
            keys[path.stem] = key.fingerprint
            algorithms[path.stem] = key.get_name()
        except Exception:
            # A malformed or unsupported public key must never authorize a host.
            continue
    counts = Counter(keys.values())
    result = {}
    for name, fingerprint in keys.items():
        try:
            _, host, port = name.split("_")
            ip = str(IPv4Address(host))
            if not 1 <= int(port) <= 65535 or port != str(int(port)):
                continue
        except ValueError:
            continue
        endpoint = ip if port == "22" else f"[{ip}]:{port}"
        if counts[fingerprint] != 1:
            duplicates.add(endpoint)
            continue
        result[endpoint] = (fingerprint, algorithms[name]) if details else fingerprint
    return (result, duplicates) if details else result


@transaction.atomic
def verify_history(check, keys, job):
    match = keys.get(check.endpoint)
    if isinstance(match, tuple):
        match = match[0]
    if check.previous or match != check.fingerprint:
        return False
    record, created = InventoryHostKey.objects.get_or_create(
        pk=check.endpoint, defaults={"fingerprint": check.fingerprint, "approved_by": job.operator, "key_algorithm": check.algorithm})
    if created:
        log_resource_change(record, "created", {}, {"fingerprint": check.fingerprint,
            "source": "Xshell", "approved_by": job.operator, "job": job.pk.hex}, ["fingerprint", "approved_by"])
        log_security_event("sensitive_action", "medium", f"Xshell 历史公钥自动核验通过 {check.endpoint}",
                           username=job.operator)
    return record.fingerprint == check.fingerprint
