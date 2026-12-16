"""Transport policy shared by Django, bootstrap and standalone DB clients."""
import os
import ssl

import certifi
from django.core.exceptions import ImproperlyConfigured


def require_tls():
    value = os.getenv("DB_REQUIRE_TLS", "").strip().lower()
    if value in {"", "0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    raise ImproperlyConfigured("DB_REQUIRE_TLS 必须为 true 或 false。")


def mysql_tls_options(prefix):
    ca = os.getenv(f"{prefix}_SSL_CA", "").strip()
    if prefix == "MONITORING_K8S_DB" and not ca:
        ca = os.getenv("MYSQL_SSL_CA", "").strip()
    if not require_tls() and not ca:
        return {}
    if ca:
        trust = {"ca": ca}
    else:
        paths = ssl.get_default_verify_paths()
        trust = {"ca": paths.cafile or certifi.where(), "capath": paths.capath}
    return {"ssl": {**trust, "check_hostname": True, "verify_mode": "required"}}
