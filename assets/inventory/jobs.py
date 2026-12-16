"""Read-only collection for assets already registered in ITSM."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from ipaddress import IPv4Address
from time import monotonic
from uuid import uuid4
import logging

from django.db import close_old_connections, connections
from django.db.models import Q
from django.utils import timezone

from assets.models import InventoryHostKey, ServiceInventoryJob as Job, ServiceInventoryResult as Result, VirtualMachine
from core.locks import cache_lock
from . import host_history
from .rows import inventory_rows
from .schemas import AssetRead, BatchInventoryJobSummary, ConnectionResult, InventoryResponse
from .ssh_inventory import SSHConnectionInfo, SSHSession, HostKeyCheck, InventoryError, collect_inventory, test_connection

logger = logging.getLogger(__name__)
LINUX = ("linux", "centos", "ubuntu", "debian", "rhel", "red hat", "rocky", "alma", "suse", "fedora")
pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="itsm-inventory")


def machines():
    condition = Q()
    for name in LINUX:
        condition |= Q(os_name__icontains=name)
    return VirtualMachine.objects.filter(condition).order_by("pk")


def describe(vm):
    return AssetRead(
        id=vm.pk, host_ip=vm.host_ip, vm_ip=vm.vm_ip, operating_system=vm.os_name,
        system_version=vm.os_version, username=vm.login_name, ssh_port=vm.remote_port,
        cpu=vm.cpu, memory_gb=vm.memory, disk_gb=vm.disk, applicant=vm.applicant,
        department=vm.department, purpose=vm.purpose, environment=vm.environment,
        activated_on=vm.open_date, usage_status=vm.in_use_label, expires_on=vm.end_date,
    )


def collect(vm, kind, preferred_key=""):
    try:
        ip = IPv4Address((vm.vm_ip or "").strip())
    except ValueError:
        raise InventoryError("虚拟机 IP 无效") from None
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise InventoryError("不支持该主机地址")
    if not vm.login_name or not 1 <= (vm.remote_port or 0) <= 65535:
        raise InventoryError("请核对资产登录名和远程端口")
    password = vm.boot_password_plaintext
    if not password:
        raise InventoryError("资产未配置连接凭据")
    with cache_lock(f"services:host:{ip}", timeout=600) as acquired:
        if not acquired:
            raise InventoryError("主机采集中或锁不可用，请稍后重试")
        endpoint = str(ip) if vm.remote_port == 22 else f"[{ip}]:{vm.remote_port}"
        pinned = InventoryHostKey.objects.filter(pk=endpoint).values_list("key_algorithm", flat=True).first()
        if pinned is not None:
            preferred_key = pinned
        connection = SSHConnectionInfo(str(ip), vm.remote_port, vm.login_name, password)
        try:
            with SSHSession(connection, connect_timeout=10, command_timeout=20, preferred_key=preferred_key) as session:
                if kind == "connection":
                    hostname, system = test_connection(session)
                    return dict(connected=True, asset_id=vm.pk, target_ip=str(ip),
                                hostname=hostname, operating_system=system)
                data = collect_inventory(session)
        except HostKeyCheck:
            raise
        except (InventoryError, OSError, EOFError, ValueError) as exc:
            msg = str(exc).replace(password, "***")
            if "known_hosts" in msg or "known_hosts" in str(getattr(exc, "__cause__", "")):
                raise InventoryError("主机密钥未受信任，请核对服务端 known_hosts") from None
            if "Authentication failed" in msg:
                raise InventoryError("SSH 认证失败，请核对资产凭据") from None
            raise InventoryError("SSH 连接或读取失败，请核对主机密钥、网络及账号权限") from None
    return InventoryResponse(asset=describe(vm), target_ip=str(ip), init_system=data.init_system,
                             collected_at=data.collected_at, services=data.services,
                             unmatched_listeners=data.unmatched_listeners, warnings=data.warnings)


def scan_one(job, asset_id, history, duplicates):
    close_old_connections()
    try:
        return save_result(job, asset_id, history=history, duplicates=duplicates)
    finally:
        connections.close_all()


def save_result(job, asset_id, *, interactive=False, history=None, duplicates=()):
    start = monotonic()
    vm = machines().filter(pk=asset_id).first()
    asset = describe(vm) if vm else None
    error = None
    verified = False
    verification_reason = ""
    try:
        if not vm:
            raise InventoryError("资产已移除或操作系统已变更")
        try:
            ip = (vm.vm_ip or "").strip()
            endpoint = ip if vm.remote_port == 22 else f"[{ip}]:{vm.remote_port}"
            entry = (history or {}).get(endpoint)
            algorithm = entry[1] if isinstance(entry, tuple) else ""
            data = collect(vm, job.kind, preferred_key=algorithm)
        except HostKeyCheck as check:
            if job.kind != "connection" or not history or not host_history.verify_history(check, history, job):
                if check.previous:
                    verification_reason = "与 ITSM 已登记指纹不一致，请核实主机或密钥变更。"
                elif history is None:
                    verification_reason = "本次未启用 Xshell 历史公钥核验。"
                elif check.endpoint in duplicates:
                    verification_reason = "多个 Xshell 地址共用此历史公钥，无法唯一确认主机。"
                elif not entry:
                    verification_reason = "Xshell 没有此 IP 和端口的可用历史公钥。"
                elif algorithm and check.algorithm != algorithm:
                    verification_reason = f"密钥类型不同，历史 {algorithm}，当前 {check.algorithm}。"
                else:
                    verification_reason = "当前主机公钥与 Xshell 历史记录不一致，请核实变更。"
                raise
            verified = True
            # Reconnect through the normal pinned-key policy before authentication.
            data = collect(vm, job.kind)
        if job.kind == "inventory":
            rows = [row.model_dump(mode="json") for row in inventory_rows(asset, data)]
    except InventoryError as exc:
        if interactive and isinstance(exc, HostKeyCheck):
            raise
        error = str(exc)
    except Exception as exc:
        logger.error("Inventory asset %s failed (%s)", asset_id, type(exc).__name__)
        error = "采集异常，请检查资产配置及服务日志"
    identity = dict(asset_id=asset_id, vm_ip=asset.vm_ip or "—" if asset else "—",
                    operating_system=asset.operating_system if asset else "—",
                    system_version=asset.system_version or "" if asset else "")
    if job.kind == "connection":
        rows = [ConnectionResult(**identity, username=asset.username if asset else None,
                ssh_port=asset.ssh_port if asset else None, checked_at=timezone.now(),
                elapsed_ms=round((monotonic()-start)*1000), status="failed" if error else "success",
                hostname=None if error else data["hostname"], error=error).model_dump(mode="json")]
    elif error:
        rows = [dict(**identity, row_type="host", scan_status="failed", error=error)]
    if verification_reason:
        rows[0]["verification_reason"] = verification_reason
    counts = Counter(row.get("risk_level", "unknown") for row in rows)
    counts["total"] = len(rows)
    if verified:
        counts["history_verified"] = 1
    Result.objects.update_or_create(job=job, asset_id=asset_id, defaults={
        "successful": not error, "payload": rows, "counts": dict(counts),
    })
    return not error


def run(job_id, ids, use_history=False):
    close_old_connections()
    try:
        job = Job.objects.get(pk=job_id)
        history, duplicates = host_history.unique_keys(details=True) if use_history else (None, ())
        with ThreadPoolExecutor(max_workers=4) as workers:
            tasks = [workers.submit(scan_one, job, pk, history, duplicates) for pk in ids]
            for task in as_completed(tasks):
                task.result()
                Job.objects.filter(pk=job_id).update(updated_at=timezone.now())
        job.completed_at = timezone.now()
        job.save(update_fields=["completed_at", "updated_at"])
        old = list(Job.objects.filter(kind=job.kind, completed_at__isnull=False).values_list("pk", flat=True)[3:])
        Job.objects.filter(pk__in=old).delete()
    except Exception as exc:
        logger.error("Inventory job %s interrupted (%s)", job_id, type(exc).__name__)
        Job.objects.filter(pk=job_id).update(interrupted=True, completed_at=timezone.now())
    finally:
        connections.close_all()


def start(kind, user, use_history=False):
    with cache_lock("services:start", timeout=30) as acquired:
        if not acquired:
            return None, False
        Job.objects.filter(completed_at=None, updated_at__lt=timezone.now()-timedelta(minutes=30)).update(
            completed_at=timezone.now(), interrupted=True)
        active = Job.objects.filter(completed_at=None).first()
        if active:
            return active, False
        ids = list(machines().values_list("pk", flat=True))
        job = Job.objects.create(pk=uuid4(), kind=kind, operator=user.get_username(), total_hosts=len(ids))
        pool.submit(run, job.pk, ids, use_history)
        return job, True


def summary(job):
    counts = Counter()
    success = failed = 0
    for ok, values in job.results.values_list("successful", "counts"):
        counts.update(values)
        success += int(ok)
        failed += int(not ok)
    return BatchInventoryJobSummary(
        job_id=job.pk.hex, status="completed" if job.completed_at else "running",
        total_hosts=job.total_hosts, completed_hosts=success+failed, successful_hosts=success,
        history_verified=counts["history_verified"],
        failed_hosts=failed, row_count=counts["total"], created_at=job.created_at,
        started_at=job.created_at, completed_at=job.completed_at,
        risk_row_count=sum(counts[k] for k in ("high", "medium", "low")),
        high_risk_count=counts["high"], medium_risk_count=counts["medium"],
        low_risk_count=counts["low"], unknown_risk_count=counts["unknown"],
    )
