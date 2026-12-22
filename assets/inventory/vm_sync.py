from django.db import transaction

from assets.models import PhysicalHost, VirtualMachine, XenGuestLink


def addresses(guest, field):
    return {v.strip().lower() for v in guest.get(field) or [] if v and v.strip() not in ("", "-")}


def match_guests(assets, guests):
    """One match per guest. Reserve stable identities before considering legacy IPs."""
    available = {asset.pk: asset for asset in assets}
    matches = {}
    for field in ("uuid", "macs", "ips"):
        for index, guest in enumerate(guests):
            if index in matches:
                continue
            for pk, asset in available.items():
                link = getattr(asset, "xenguestlink", None)
                if field == "uuid":
                    matched = link and link.uuid and link.uuid == guest.get("uuid")
                elif field == "macs":
                    matched = (link and not (link.uuid and guest.get("uuid"))
                               and addresses(guest, field).intersection(link.macs))
                else:
                    matched = not link and (asset.vm_ip or "").strip() in addresses(guest, field)
                if matched:
                    matches[index] = asset
                    del available[pk]
                    break
    return matches


def sync_vm_assets(host_ip, guests):
    if not guests:
        return 0
    return _sync_host(host_ip, guests)


@transaction.atomic
def _sync_host(host_ip, guests):
    host_ip = (host_ip or "").strip()
    if not host_ip or not PhysicalHost.objects.select_for_update().filter(
        server_ip=host_ip, purpose=PhysicalHost.XEN_PURPOSE
    ).first():
        return 0
    assets = list(VirtualMachine.objects.filter(host_ip=host_ip).select_related("xenguestlink"))
    matches = match_guests(assets, guests)
    created = 0
    for index, guest in enumerate(guests):
        uuid = guest.get("uuid") or None
        macs = sorted(addresses(guest, "macs"))
        ips = addresses(guest, "ips")
        ip = next(iter(ips)) if len(ips) == 1 else None
        if not uuid and not macs and not ip:
            continue
        asset = matches.get(index)
        if not asset and uuid:
            # Follow the same Xen VM when it moves to a different host.
            existing = XenGuestLink.objects.select_related("asset").filter(uuid=uuid).first()
            if existing:
                asset = existing.asset
        values = {
            "host_ip": host_ip, "cpu": int(guest["cpu"]),
            "memory": round(float(guest["memory"].rstrip("G"))),
            "disk": round(float(guest["disk"].rstrip("G"))),
        }
        if ip and (not asset or not asset.vm_ip):
            values["vm_ip"] = ip
        if asset is None:
            asset = VirtualMachine.objects.create(**values)
            created += 1
        else:
            changes = {k: v for k, v in values.items() if getattr(asset, k) != v}
            if changes:
                VirtualMachine.objects.filter(pk=asset.pk).update(**changes)
        link = getattr(asset, "xenguestlink", None)
        identity = {"uuid": uuid or (link and link.uuid), "macs": macs, "name": guest.get("name", "")}
        if not link or any(getattr(link, k) != v for k, v in identity.items()):
            XenGuestLink.objects.update_or_create(asset=asset, defaults=identity)
    return created
