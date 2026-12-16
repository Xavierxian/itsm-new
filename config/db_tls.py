"""Transport policy shared by Django, bootstrap and standalone DB clients."""
import os
import ssl

import certifi


def require_tls():
    # Only the explicitly selected development profile supports legacy servers.
    return os.getenv("DJANGO_ENV", "").strip().lower() != "development"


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
