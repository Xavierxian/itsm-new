from .schemas import BatchInventoryRow, PortInfo
from .ssh_inventory import _deduplicate_ports
from .risk_analysis import assess_inventory_row


def inventory_rows(asset, inventory):
    rows = [
        BatchInventoryRow(
            asset_id=asset.id,
            vm_ip=asset.vm_ip or "--",
            operating_system=asset.operating_system or "--",
            system_version=asset.system_version or "",
            service_name=service.name,
            description=service.description,
            state=service.state,
            sub_state=service.sub_state,
            startup_state=service.startup_state,
            auto_start=service.auto_start,
            main_pid=service.main_pid,
            ports=service.ports,
            row_type=service.source,
            process_names=service.process_names,
            process_ids=service.process_ids,
            published_ports=service.published_ports,
            scan_status="success",
        )
        for service in inventory.services
    ]
    # Group endpoints by process instance, preserving distinct instances/PIDs.
    listener_groups: dict[tuple[str | None, int | None], list[PortInfo]] = {}
    for listener in inventory.unmatched_listeners:
        listener_groups.setdefault((listener.process, listener.pid), []).append(listener)
    rows.extend(
        BatchInventoryRow(
            asset_id=asset.id,
            vm_ip=asset.vm_ip or "--",
            operating_system=asset.operating_system or "--",
            system_version=asset.system_version or "",
            service_name=process or "未知监听进程",
            description="检测到监听端口，未关联到已注册服务；自启动状态未知",
            state="active",
            sub_state="listening",
            main_pid=pid,
            ports=_deduplicate_ports(listeners),
            row_type="listener",
            scan_status="success",
        )
        for (process, pid), listeners in listener_groups.items()
    )
    if not rows:
        rows.append(BatchInventoryRow(asset_id=asset.id, vm_ip=asset.vm_ip, operating_system=asset.operating_system,
                                      system_version=asset.system_version or "", row_type="host", scan_status="success"))
    return [assess_inventory_row(row) for row in rows]


def filter_rows(rows, search=None, scan_status=None, auto_start=None, risk_level=None, runtime_status=None):
    keyword = (search or "").strip().lower()
    if keyword:
        rows = [row for row in rows if keyword in _search_text(row)]
    if scan_status is not None:
        rows = [row for row in rows if row.scan_status == scan_status]
    if runtime_status is not None:
        rows = [row for row in rows if row.runtime_status == runtime_status]
    if auto_start is not None:
        rows = [row for row in rows if row.auto_start is auto_start]
    if risk_level == "risky":
        rows = [row for row in rows if row.risk_level in {"high", "medium", "low"}]
    elif risk_level is not None:
        rows = [row for row in rows if row.risk_level == risk_level]
    return rows

def _search_text(row: BatchInventoryRow) -> str:
    ports = " ".join(f"{port.address}:{port.port} {port.process or ''}" for port in row.ports)
    return " ".join(
        (
            row.vm_ip,
            row.operating_system,
            row.system_version,
            row.service_name or "",
            row.description,
            row.startup_state or "",
            row.error or "",
            " ".join(row.process_names),
            " ".join(str(port.host_port) for port in row.published_ports),
            ports,
        )
    ).lower()
