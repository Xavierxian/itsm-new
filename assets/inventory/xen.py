import os
import re
import time
from contextlib import contextmanager
from ipaddress import IPv4Address
from uuid import uuid4

import paramiko
from django.core import signing

from django.contrib.auth.decorators import login_required, permission_required
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from assets.models import InventoryHostKey, PhysicalHost
from core.locks import cache_lock
from core.arp import arp_key
from core.secret_store import MASKED_SECRET_PLACEHOLDER
from logs.utils import log_security_event
from .host_history import history_dir, read_public_key
from .vm_sync import sync_vm_assets
from .ssh_inventory import HostKeyCheck, InventoryError, SSHConnectionInfo, SSHSession

XEN_INTERVAL = 3 * 60 * 60


def xen_key(pk):
    return f"assets:xen-guests:v1:{pk}"


# No browser or asset values are interpolated into the remote shell.
VM_COMMAND = r"""
set -eo pipefail
xe vm-list is-control-domain=false --minimal | tr ',' '\n' |
while IFS= read -r u || [ -n "$u" ]; do
    [ -z "$u" ] && continue
    n=$(xe vm-param-get uuid="$u" param-name=name-label | tr '\t\r\n' '   ')
    state=$(xe vm-param-get uuid="$u" param-name=power-state)
    cpu=$(xe vm-param-get uuid="$u" param-name=VCPUs-at-startup)
    mem_b=$(xe vm-param-get uuid="$u" param-name=memory-static-max)
    disk_b=0
    disks=$(xe vbd-list vm-uuid="$u" type=Disk params=vdi-uuid --minimal | tr ',' ' ')
    for vdi in $disks; do
        vb=$(xe vdi-param-get uuid="$vdi" param-name=virtual-size)
        disk_b=$((disk_b + vb))
    done
    vifs=$(xe vif-list vm-uuid="$u" --minimal)
    if [ -z "$vifs" ]; then
        printf '%s\t%s\t-\t%s\t%s\t%s\t%s\n' "$u" "$n" "$cpu" "$mem_b" "$disk_b" "$state"
        continue
    fi
    printf '%s\n' "$vifs" | tr ',' '\n' |
    while IFS= read -r v || [ -n "$v" ]; do
        [ -z "$v" ] && continue
        m=$(xe vif-param-get uuid="$v" param-name=MAC | tr '[:upper:]' '[:lower:]')
        printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$u" "$n" "$m" "$cpu" "$mem_b" "$disk_b" "$state"
    done
done | sort -u
"""


def parse_guests(output):
    guests = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) == 6:
            uuid, name, mac, cpu, memory, disk = fields
            power_state = "running"
        elif len(fields) == 7:
            uuid, name, mac, cpu, memory, disk, power_state = fields
        else:
            raise ValueError("Invalid VM record")
        if mac != "-" and not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            raise ValueError("Invalid MAC")
        guest = guests.setdefault(uuid, {
            "uuid": uuid, "name": name.strip(), "macs": [], "cpu": int(cpu),
            "memory": f"{int(memory) / 2**30:.1f}G", "disk": f"{int(disk) / 2**30:.1f}G",
            "power_state": power_state.strip().lower(),
        })
        if mac not in guest["macs"]:
            guest["macs"].append(mac)
    return sorted(guests.values(), key=lambda item: item["name"].casefold())


def add_arp_ips(guests, arp_snapshot=None):
    snapshot = arp_snapshot if arp_snapshot is not None else (cache.get(arp_key()) or {})
    by_mac = {}
    for row in snapshot.get("rows", []):
        if len(row) >= 2:
            mac = row[1].strip().lower().replace("-", "").replace(":", "")
            if re.fullmatch(r"[0-9a-f]{12}", mac):
                by_mac.setdefault(mac, []).append(row[0].strip())
    for guest in guests:
        guest["ips"] = list(dict.fromkeys(ip for mac in guest.get("macs", []) for ip in by_mac.get(mac.lower().replace(":", ""), [])))
    return guests


@contextmanager
def xen_ssh(host):
    if host.collection_disabled:
        raise ValueError("该主机用途已停用，跳过采集")
    ip = IPv4Address((host.server_ip or "").strip())
    port = int(host.port or "22")
    if not 1 <= port <= 65535 or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise ValueError("Invalid endpoint")
    endpoint = str(ip) if port == 22 else f"[{ip}]:{port}"
    pin = InventoryHostKey.objects.filter(pk=endpoint).first()
    key = None
    if not pin and not os.getenv("ITSM_INVENTORY_KNOWN_HOSTS", "").strip():
        try:
            key = read_public_key(history_dir() / f"key_{ip}_{port}.pub")
        except FileNotFoundError:
            pass  # PlatformHostKeys will request verification before authentication.
        except Exception:
            raise InventoryError("Missing host key") from None
    password = host.login_password_plaintext or host.login_password
    if not password or password == MASKED_SECRET_PLACEHOLDER:
        raise ValueError("Missing password")
    connection = SSHConnectionInfo(str(ip), port, "root", password)
    try:
        with SSHSession(connection, 8, 90, preferred_key=pin.key_algorithm if pin else "", trusted_key=key) as ssh:
            yield ssh
    except InventoryError as exc:
        cause = exc.__cause__
        if key and isinstance(cause, paramiko.BadHostKeyException):
            raise HostKeyCheck(endpoint, cause.key.fingerprint, None, cause.key.get_name()) from None
        raise


def collect_guests(host):
    with xen_ssh(host) as ssh:
        output = ssh.run(VM_COMMAND).stdout
    return add_arp_ips(parse_guests(output))


def collect_xen_resources(ssh):
    host_uuid = ssh.run("xe host-list --minimal", timeout=12).stdout.strip()
    memory_total = ssh.run(f"xe host-param-get uuid={host_uuid} param-name=memory-total", timeout=12).stdout.strip()
    memory_free = ssh.run(f"xe host-param-get uuid={host_uuid} param-name=memory-free", timeout=12).stdout.strip()
    disk_output = ssh.run("df -B1 -P | grep '^/dev/mapper/XSLocalEXT' | awk '{print $2,$3,$4; exit}'", timeout=12).stdout.strip()
    try:
        memory_bytes = int(memory_total.splitlines()[0].strip())
        memory_free_bytes = int(memory_free.splitlines()[0].strip())
        disk_bytes, disk_used_bytes, disk_remaining_bytes = (int(value) for value in disk_output.split())
        values = [memory_bytes, memory_bytes - memory_free_bytes, memory_free_bytes, disk_bytes, disk_used_bytes, disk_remaining_bytes]
        return tuple(str(round(value / 2**30)) for value in values)
    except (TypeError, ValueError, ZeroDivisionError):
        raise InventoryError("主机内存或磁盘信息格式异常") from None


def collect_ubuntu_resources(host):
    with xen_ssh(host) as ssh:
        memory_output = ssh.run("free -b | awk '/^Mem:/ {print $2, $3, $7; exit}'", timeout=12).stdout.strip()
        disk_total_output = ssh.run("lsblk -b -dn -o SIZE,TYPE", timeout=12).stdout
        disk_used_output = ssh.run("df -B1 -P / | awk 'NR==2 {print $3, $4; exit}'", timeout=12).stdout.strip()
    try:
        memory_bytes, memory_used_bytes, memory_remaining_bytes = (int(value) for value in memory_output.split())
        disk_bytes = sum(int(parts[0]) for parts in (line.split() for line in disk_total_output.splitlines()) if len(parts) >= 2 and parts[1] == "disk")
        disk_used_bytes, disk_remaining_bytes = (int(value) for value in disk_used_output.split())
        values = [memory_bytes, memory_used_bytes, memory_remaining_bytes, disk_bytes, disk_used_bytes, disk_remaining_bytes]
        return tuple(str(round(value / 2**30)) for value in values)
    except (TypeError, ValueError, ZeroDivisionError):
        raise InventoryError("Ubuntu 主机内存或磁盘信息格式异常") from None


@contextmanager
def inventory_lock(key):
    # Shared with VM power-state updates. Allow for host queries plus the VM list.
    token = uuid4().hex
    if not cache.add(key + ":busy", token, timeout=210):
        raise InventoryError("此主机正在查询，请稍后重试。")
    try:
        yield
    finally:
        if cache.get(key + ":busy") == token:
            cache.delete(key + ":busy")


def refresh_cached_guests(host):
    """A manual guest-only refresh must not postpone or cancel a host refresh."""
    key = xen_key(host.pk)
    with inventory_lock(key):
        guests = collect_guests(host)
        sync_vm_assets(host.server_ip, guests)
        snapshot = cache.get(key) or {}
        snapshot.update(guests=guests, updated=time.time())
        cache.set(key, snapshot, timeout=None)
        return guests


@transaction.atomic
def save_host_measurement(host, measurements):
    current = PhysicalHost.objects.select_for_update().only("server_ip", "purpose").get(pk=host.pk)
    if current.collection_disabled or current.server_ip != host.server_ip or current.purpose != host.purpose:
        raise InventoryError("主机信息已变更，请重新采集。")
    values = dict(zip(PhysicalHost.CAPACITY_FIELDS, map(int, measurements), strict=True))
    for field in ("memory", "disk"):
        total, used, available = values[field], values[field + "_used"], values[field + "_remaining"]
        # df Avail excludes reserved space. Never derive it by subtracting virtual sizes.
        if total <= 0 or not 0 <= used <= total or not 0 <= available <= total:
            raise InventoryError("主机容量数据异常，保留上次采集结果。")
    for field, value in values.items():
        setattr(host, field, str(value))
    host.save(update_fields=list(PhysicalHost.CAPACITY_FIELDS))


def inventory_due(snapshot, now):
    return snapshot.get("interval") != XEN_INTERVAL or snapshot.get("next", 0) <= now


def refresh_host_resources(host, *, due_at=None):
    key = xen_key(host.pk)
    with inventory_lock(key):
        snapshot = cache.get(key) or {}
        if due_at is not None and not inventory_due(snapshot, due_at):
            return snapshot.get("guests", [])
        if host.collection_disabled:
            return []
        cache.set(key + ":resource", {"state": "running", "error": ""}, timeout=None)
        host_error = None
        if host.collection_type == "xen":
            with xen_ssh(host) as ssh:
                try:
                    measurements = collect_xen_resources(ssh)
                except InventoryError as exc:
                    # A missing XSLocalEXT mount should not stop working VM inventory.
                    host_error = exc
                else:
                    save_host_measurement(host, measurements)
                output = ssh.run(VM_COMMAND).stdout
            guests = add_arp_ips(parse_guests(output))
            sync_vm_assets(host.server_ip, guests)
            if host_error:
                snapshot.update(guests=guests, updated=time.time())
                cache.set(key, snapshot, timeout=None)
                raise InventoryError(f"虚拟机已同步，物理机资源读取失败：{host_error}") from host_error
        elif host.collection_type == "ubuntu":
            save_host_measurement(host, collect_ubuntu_resources(host))
            guests = []
        else:
            raise InventoryError("未配置该用途的采集方式")
        now = time.time()
        cache.set(key, {"guests": guests, "updated": now, "next": now + XEN_INTERVAL, "interval": XEN_INTERVAL}, timeout=None)
        cache.set(key + ":resource", {"state": "success", "error": "", "updated": now}, timeout=None)
        return guests


def verify_key(request, host, challenge):
    if not request.user.has_perm("assets.change_physicalhost"):
        return False
    try:
        user, pk, endpoint, fingerprint, algorithm = signing.loads(challenge, salt="xen-host", max_age=300)
        ip, port = str(IPv4Address(host.server_ip.strip())), int(host.port or "22")
    except (signing.BadSignature, ValueError, AttributeError):
        return False
    if (user, pk, endpoint) != (request.user.pk, host.pk, ip if port == 22 else f"[{ip}]:{port}"):
        return False
    _, created = InventoryHostKey.objects.get_or_create(pk=endpoint, defaults={
        "fingerprint": fingerprint, "key_algorithm": algorithm, "approved_by": request.user.get_username(),
    })
    if created:
        log_security_event("sensitive_action", "medium", f"核验物理机 SSH 指纹 {endpoint}", request, request.user)
    return created


def guest_snapshot_response(pk, *, cached):
    snapshot = cache.get(xen_key(pk)) or {}
    return JsonResponse({
        "guests": snapshot.get("guests", []),
        "remaining_ms": max(0, round((snapshot.get("next", 0) - time.time()) * 1000)),
        "cached": cached and "guests" in snapshot,
        "retry": bool(snapshot.get("retry")),
    })


@login_required
@permission_required("assets.view_physicalhost", raise_exception=True)
@never_cache
@require_http_methods(["GET", "POST"])
def host_guests(request, pk):
    host = get_object_or_404(PhysicalHost, pk=pk, purpose=PhysicalHost.XEN_PURPOSE)
    if not host.can_list_guests:
        return JsonResponse({"error": "该用途不支持查询。"}, status=403)
    if request.method == "GET":
        return guest_snapshot_response(pk, cached=True)
    if "challenge" in request.POST and not verify_key(request, host, request.POST["challenge"]):
        return JsonResponse({"error": "核验已过期、无权限或指纹已登记，请重新查询。"}, status=409)
    with cache_lock(f"xen:guests:{pk}", timeout=160) as acquired:
        if not acquired:
            return JsonResponse({"error": "此主机正在查询或锁不可用，请稍后重试。"}, status=409)
        try:
            refresh_cached_guests(host)
            return guest_snapshot_response(pk, cached=False)
        except HostKeyCheck as check:
            if check.previous or not request.user.has_perm("assets.change_physicalhost"):
                return JsonResponse({"error": "主机指纹未通过校验，已阻止登录，请联系管理员。"}, status=409)
            payload = [request.user.pk, host.pk, check.endpoint, check.fingerprint, check.algorithm]
            return JsonResponse({
                "error": f"请通过主机控制台核对 {check.endpoint} 的 {check.algorithm} 指纹：{check.fingerprint}",
                "challenge": signing.dumps(payload, salt="xen-host"),
            }, status=409)
        except (InventoryError, OSError, EOFError, ValueError) as exc:
            if isinstance(exc.__cause__, TimeoutError) or isinstance(exc, TimeoutError):
                return JsonResponse({"error": "SSH 连接或查询超时，请检查网络和主机状态。"}, status=504)
            return JsonResponse({"error": "读取失败，请核对主机地址、SSH 指纹、凭据和 xe 命令。"}, status=502)


@login_required
@permission_required("assets.change_physicalhost", raise_exception=True)
@never_cache
@require_http_methods(["GET", "POST"])
def refresh_all_hosts(request):
    queryset = PhysicalHost.objects.all()
    if request.method == "GET":
        hosts = [h for h in queryset.only("pk", "purpose", *PhysicalHost.CAPACITY_FIELDS) if not h.collection_disabled]
        statuses = cache.get_many([xen_key(h.pk) + ":resource" for h in hosts])
        result = {}
        for host in hosts:
            status = dict(statuses.get(xen_key(host.pk) + ":resource") or {})
            if status.get("state") in ("success", "failed") and host.collection_type in ("xen", "ubuntu"):
                status["capacity"] = {field: getattr(host, field) for field in PhysicalHost.CAPACITY_FIELDS}
                status["capacity"]["memory_usage"] = host.memory_usage
                status["capacity"]["disk_usage"] = host.disk_usage
                if status["state"] == "success" and not host.disk:
                    status["state"] = "unmeasured"
            result[str(host.pk)] = status
        return JsonResponse({"statuses": result})
    queued = 0
    for host in queryset.only("pk", "purpose"):
        if host.collection_disabled:
            continue
        snapshot = cache.get(xen_key(host.pk)) or {}
        snapshot["next"] = 0
        snapshot["interval"] = XEN_INTERVAL
        snapshot["resource_refresh"] = True
        cache.set(xen_key(host.pk), snapshot, timeout=None)
        cache.set(xen_key(host.pk) + ":resource", {"state": "queued", "error": ""}, timeout=None)
        queued += 1
    return JsonResponse({"queued": queued, "message": f"已加入 {queued} 台实体机刷新队列"})


@login_required
@permission_required("assets.change_physicalhost", raise_exception=True)
@never_cache
@require_http_methods(["POST"])
def refresh_one_host(request, pk):
    host = get_object_or_404(PhysicalHost, pk=pk)
    if host.collection_disabled:
        return JsonResponse({"error": "该主机用途已停用，未执行刷新。"}, status=409)
    snapshot = cache.get(xen_key(pk)) or {}
    snapshot["next"] = 0
    snapshot["interval"] = XEN_INTERVAL
    snapshot["resource_refresh"] = True
    cache.set(xen_key(pk), snapshot, timeout=None)
    cache.set(xen_key(pk) + ":resource", {"state": "queued", "error": ""}, timeout=None)
    return JsonResponse({"message": "已加入刷新队列"})
