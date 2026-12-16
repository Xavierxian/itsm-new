"""Read local Docker metadata and actual listeners without executing inside containers."""

from __future__ import annotations

import json
import re
import shlex

from .schemas import PublishedPort, ServiceInfo
from .ssh_inventory import (
    CommandResult,
    InventoryError,
    SSHSession,
    _deduplicate_ports,
    _parse_ss,
)

DOCKER = "docker -H unix:///var/run/docker.sock"
# Deliberately select fields: full inspect includes environment variables and secrets.
INSPECT_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Config.Image}},'
    '"status":{{json .State.Status}},"pid":{{json .State.Pid}},'
    '"restart":{{json .HostConfig.RestartPolicy.Name}},'
    '"network_mode":{{json .HostConfig.NetworkMode}},'
    '"ports":{{json .NetworkSettings.Ports}}}'
)


def _published_ports(metadata: dict) -> list[PublishedPort]:
    ports = []
    for endpoint, mappings in (metadata.get("ports") or {}).items():
        number, separator, protocol = endpoint.partition("/")
        if not separator or not number.isdigit():
            continue
        for mapping in mappings or []:
            host_port = str(mapping.get("HostPort", ""))
            if host_port.isdigit():
                ports.append(PublishedPort(
                    host_address=mapping.get("HostIp") or "*",
                    host_port=int(host_port), container_port=int(number), protocol=protocol,
                ))
    return ports


def collect_docker_services(session: SSHSession) -> tuple[list[ServiceInfo], list[str]]:
    listing = session.run(
        f"if command -v docker >/dev/null 2>&1; then {DOCKER} ps -aq --no-trunc; fi",
        check=False,
    )
    if listing.exit_status != 0:
        return [], ["Docker 容器清单读取失败，请检查本机 Docker 状态和访问权限"]
    ids = [line.strip() for line in listing.stdout.splitlines()
           if re.fullmatch(r"[0-9a-f]{12,64}", line.strip())]
    services: list[ServiceInfo] = []
    warnings: list[str] = []
    for start in range(0, len(ids), 50):
        inspected = session.run(
            f"{DOCKER} inspect --format {shlex.quote(INSPECT_FORMAT)} "
            + " ".join(ids[start : start + 50]), check=False,
        )
        if inspected.exit_status != 0:
            warnings.append("部分 Docker 容器详情读取失败，容器可能已退出或被删除")
        for line in inspected.stdout.splitlines():
            try:
                metadata = json.loads(line)
                container_id = metadata["id"]
                if not re.fullmatch(r"[0-9a-f]{12,64}", container_id):
                    raise ValueError("invalid container id")
                services.append(_container_service(session, metadata, warnings))
            except (ValueError, KeyError, TypeError):
                warnings.append("部分 Docker 容器详情无法解析")
    return services, warnings


def _container_service(session: SSHSession, metadata: dict, warnings: list[str]) -> ServiceInfo:
    container_id = metadata["id"]
    name = str(metadata.get("name") or container_id[:12]).lstrip("/")
    status = metadata.get("status", "unknown")
    pid = int(metadata.get("pid") or 0)
    running = status == "running"
    process_names: set[str] = set()
    process_ids: set[int] = set()
    ports = []
    if running and pid > 0:
        # ss runs from the host in the container's network namespace only; no docker exec.
        try:
            probe = session.run(
                f"{DOCKER} top {container_id} -eo pid,comm; "
                "printf '\\n__LISTENERS__\\n'; "
                f"nsenter -t {pid} -n -- ss -H -lntup 2>/dev/null",
                check=False,
            )
        except InventoryError:
            probe = CommandResult("", "", 1)
        processes_text, separator, listeners_text = probe.stdout.partition("__LISTENERS__\n")
        for line in processes_text.splitlines():
            fields = line.split(maxsplit=1)
            if len(fields) == 2 and fields[0].isdigit():
                process_ids.add(int(fields[0]))
                process_names.add(fields[1])
        if not process_ids:
            warnings.append(f"Docker 容器 {name} 的进程列表不可用")
        if probe.exit_status != 0 or not separator:
            warnings.append(f"Docker 容器 {name} 的实际监听端口不可用；映射不代表正在监听")
        else:
            # Host networking/shared namespaces contain other containers' sockets too.
            # Only attach sockets with a PID proven to belong to this container.
            listeners = _parse_ss(listeners_text)
            ports = _deduplicate_ports([port for port in listeners if port.pid in process_ids])
            if any(port.pid is None for port in listeners):
                warnings.append(f"Docker 容器 {name} 的部分端口缺少 PID，未关联到容器")
    state, sub_state = (
        ("active", "running") if running else
        ("inactive", "dead") if status in {"created", "exited", "dead"} else
        ("activating", "auto-restart") if status == "restarting" else
        ("unknown", status)
    )
    restart = metadata.get("restart") or "no"
    description = (
        f"Docker 容器：{name} · 镜像：{metadata.get('image', '')} · "
        f"进程：{', '.join(sorted(process_names)) or '未读取/未运行'} · "
        f"容器重启策略：{restart} · 网络：{metadata.get('network_mode', 'unknown')}"
    )
    return ServiceInfo(
        name=f"{name} [Docker]", description=description, source="container",
        state=state, sub_state=sub_state, startup_state=f"容器策略：{restart}",
        auto_start=None, main_pid=pid or None, ports=ports,
        process_names=sorted(process_names), process_ids=sorted(process_ids),
        published_ports=_published_ports(metadata),
    )
