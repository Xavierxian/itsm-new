from __future__ import annotations

import re
import os
import base64
import hashlib
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime

import paramiko

from .schemas import PortInfo, ServiceInfo


class InventoryError(RuntimeError):
    pass


@dataclass(frozen=True)
class SSHConnectionInfo:
    host: str
    port: int
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    exit_status: int


@dataclass(frozen=True)
class InventoryResult:
    init_system: str
    collected_at: datetime
    services: list[ServiceInfo]
    unmatched_listeners: list[PortInfo]
    warnings: list[str]


class HostKeyCheck(InventoryError):
    def __init__(self, endpoint, fingerprint, previous, algorithm=""):
        self.algorithm = algorithm
        self.endpoint = endpoint
        self.fingerprint = fingerprint
        self.previous = previous
        super().__init__("主机指纹已变化，请单机核验" if previous else "请先在单机查看中核验主机指纹")


class PlatformHostKeys(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        from assets.models import InventoryHostKey
        digest = hashlib.sha256(key.asbytes()).digest()
        fingerprint = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
        previous = InventoryHostKey.objects.filter(pk=hostname).values_list("fingerprint", flat=True).first()
        if previous != fingerprint:
            raise HostKeyCheck(hostname, fingerprint, previous, key.get_name())


def preferred_transport(algorithm):
    def create(sock, **kwargs):
        transport = paramiko.Transport(sock, **kwargs)
        options = transport.get_security_options()
        preferred = ("rsa-sha2-512", "rsa-sha2-256") if algorithm == "ssh-rsa" else (algorithm,)
        options.key_types = tuple(sorted(options.key_types, key=lambda name: name not in preferred))
        return transport
    return create


class SSHSession:
    def __init__(
        self,
        connection: SSHConnectionInfo,
        connect_timeout: float,
        command_timeout: float,
        preferred_key: str = "",
        trusted_key: paramiko.PKey | None = None,
    ) -> None:
        self.connection = connection
        self.command_timeout = command_timeout
        self.client = paramiko.SSHClient()
        known_hosts = os.getenv("ITSM_INVENTORY_KNOWN_HOSTS", "").strip()
        if known_hosts:
            self.client.load_host_keys(known_hosts)
            self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        elif trusted_key is not None:
            endpoint = connection.host if connection.port == 22 else f"[{connection.host}]:{connection.port}"
            self.client.get_host_keys().add(endpoint, trusted_key.get_name(), trusted_key)
            self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            self.client.set_missing_host_key_policy(PlatformHostKeys())
        try:
            self.client.connect(
                hostname=connection.host,
                port=connection.port,
                username=connection.username,
                password=connection.password,
                timeout=connect_timeout,
                banner_timeout=connect_timeout,
                auth_timeout=connect_timeout,
                look_for_keys=False,
                allow_agent=False,
                transport_factory=preferred_transport(preferred_key) if preferred_key and not known_hosts else None,
            )
        except (paramiko.SSHException, OSError, EOFError) as exc:
            self.client.close()
            raise InventoryError(f"SSH connection failed: {exc}") from exc
        except Exception:
            self.client.close()
            raise

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> SSHSession:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def run(
        self,
        command: str,
        *,
        check: bool = True,
        timeout: float | None = None,
    ) -> CommandResult:
        try:
            _, stdout, stderr = self.client.exec_command(
                command,
                timeout=timeout or self.command_timeout,
            )
            channel = stdout.channel
            channel.settimeout(timeout or self.command_timeout)
            try:
                stdout_data = stdout.read()
                stderr_data = stderr.read()
                exit_status = channel.recv_exit_status()
            finally:
                channel.close()
                stderr.channel.close()
            result = CommandResult(
                stdout=stdout_data.decode("utf-8", errors="replace"),
                stderr=stderr_data.decode("utf-8", errors="replace"),
                exit_status=exit_status,
            )
        except (paramiko.SSHException, OSError, EOFError) as exc:
            raise InventoryError(f"Remote command failed: {exc}") from exc
        if check and result.exit_status != 0:
            detail = result.stderr.strip() or f"exit status {result.exit_status}"
            raise InventoryError(f"Remote command failed: {detail}")
        return result


def _parse_unit_files(output: str) -> dict[str, str]:
    states: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(".service"):
            states[parts[0]] = parts[1]
    return states


def _parse_properties(output: str) -> list[dict[str, str]]:
    units: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in [*output.splitlines(), ""]:
        if not line.strip():
            if current.get("Id"):
                units.append(current)
            current = {}
            continue
        key, separator, value = line.partition("=")
        if separator:
            current[key] = value
    return units


def _split_endpoint(endpoint: str) -> tuple[str, int] | None:
    endpoint = endpoint.strip()
    if endpoint.startswith("[") and "]:" in endpoint:
        address, _, port_text = endpoint[1:].rpartition("]:")
    else:
        address, separator, port_text = endpoint.rpartition(":")
        if not separator:
            return None
    if not port_text.isdigit():
        return None
    return address or "*", int(port_text)


def _parse_ss(output: str) -> list[PortInfo]:
    listeners: list[PortInfo] = []
    seen: set[tuple[str, str, int, int | None]] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        protocol = parts[0].lower()
        if not protocol.startswith(("tcp", "udp")):
            continue
        endpoint = _split_endpoint(parts[4])
        if endpoint is None:
            continue
        address, port = endpoint
        process_text = " ".join(parts[6:]) if len(parts) > 6 else ""
        pids = [int(value) for value in re.findall(r"pid=(\d+)", process_text)] or [None]
        names = re.findall(r'\("([^"\\]+)"', process_text)
        for index, pid in enumerate(pids):
            key = (protocol.rstrip("6"), address, port, pid)
            if key in seen:
                continue
            seen.add(key)
            listeners.append(
                PortInfo(
                    protocol=protocol.rstrip("6"),
                    address=address,
                    port=port,
                    pid=pid,
                    process=names[index] if index < len(names) else (names[0] if names else None),
                )
            )
    return listeners


def _parse_netstat(output: str) -> list[PortInfo]:
    listeners: list[PortInfo] = []
    seen: set[tuple[str, str, int, int | None]] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].lower().startswith(("tcp", "udp")):
            continue
        protocol = parts[0].lower().rstrip("6")
        endpoint = _split_endpoint(parts[3])
        if endpoint is None:
            continue
        address, port = endpoint
        process_match = re.search(r"(\d+)/([^\s]+)$", line)
        pid = int(process_match.group(1)) if process_match else None
        process = process_match.group(2) if process_match else None
        key = (protocol, address, port, pid)
        if key not in seen:
            seen.add(key)
            listeners.append(
                PortInfo(
                    protocol=protocol,
                    address=address,
                    port=port,
                    pid=pid,
                    process=process,
                )
            )
    return listeners


def _deduplicate_ports(ports: list[PortInfo]) -> list[PortInfo]:
    unique: dict[tuple[str, str, int], PortInfo] = {}
    for port in ports:
        key = (port.protocol, port.address, port.port)
        current = unique.get(key)
        if current is None or (current.pid is None and port.pid is not None):
            unique[key] = port
    return sorted(unique.values(), key=lambda item: (item.port, item.protocol, item.address))


def _read_listeners(session: SSHSession) -> tuple[list[PortInfo], list[str]]:
    result = session.run(
        "if command -v ss >/dev/null 2>&1; then "
        "printf '__TOOL__ss\\n'; LC_ALL=C ss -H -lntup 2>/dev/null; "
        "elif command -v netstat >/dev/null 2>&1; then "
        "printf '__TOOL__netstat\\n'; LC_ALL=C netstat -lntup 2>/dev/null; "
        "else exit 127; fi",
        check=False,
    )
    if result.exit_status != 0:
        return [], ["Could not read listening ports; ensure ss or netstat is available"]
    if result.stdout.startswith("__TOOL__netstat"):
        return _parse_netstat(result.stdout), []
    return _parse_ss(result.stdout), []


def _parse_cgroups(output: str) -> dict[int, str]:
    result: dict[int, str] = {}
    current_pid: int | None = None
    for line in output.splitlines():
        if line.startswith("__PID__"):
            value = line.removeprefix("__PID__")
            current_pid = int(value) if value.isdigit() else None
            continue
        if current_pid is None:
            continue
        matches = re.findall(r"(?:^|/)([^/]+\.service)(?:/|$)", line)
        if matches:
            result[current_pid] = matches[-1]
    return result


def _parse_chkconfig(output: str) -> dict[str, str]:
    states: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0].endswith(":"):
            continue
        runlevels = {
            int(level): state
            for level, state in re.findall(r"([0-6]):(on|off)", " ".join(parts[1:]))
        }
        if runlevels:
            enabled = any(runlevels.get(level) == "on" for level in range(2, 6))
            states[parts[0]] = "enabled" if enabled else "disabled"
    return states


def _auto_start(state: str) -> bool | None:
    if state in {"enabled", "enabled-runtime", "linked", "linked-runtime"}:
        return True
    if state in {"disabled", "masked", "masked-runtime"}:
        return False
    return None


def _cgroup_command(pids: set[int]) -> str:
    pid_values = " ".join(str(pid) for pid in sorted(pids))
    return (
        f"for p in {pid_values}; do "
        "printf '__PID__%s\\n' \"$p\"; "
        'cat "/proc/$p/cgroup" 2>/dev/null; '
        "done"
    )


def _unit_properties_command(unit_names: list[str]) -> str:
    quoted_units = " ".join(shlex.quote(name) for name in unit_names)
    return (
        "LC_ALL=C systemctl show --no-pager "
        "--property=Id --property=Names --property=Description --property=LoadState "
        "--property=ActiveState --property=SubState --property=MainPID --property=UnitFileState "
        f"-- {quoted_units}"
    )


def _collect_systemd_inventory(session: SSHSession) -> InventoryResult:
    warnings: list[str] = []
    loaded_result = session.run(
        "LC_ALL=C systemctl list-units --type=service --all "
        "--no-legend --no-pager --plain"
    )
    loaded_names = {
        line.split(maxsplit=1)[0]
        for line in loaded_result.stdout.splitlines()
        if line.strip() and line.split(maxsplit=1)[0].endswith(".service")
    }

    unit_files_result = session.run(
        "LC_ALL=C systemctl list-unit-files --type=service --no-legend --no-pager",
        check=False,
    )
    startup_states = _parse_unit_files(unit_files_result.stdout)
    if unit_files_result.exit_status != 0:
        warnings.append("Could not read systemd startup states")

    # Installed but unloaded units are absent from list-units, even with --all.
    all_names = loaded_names | set(startup_states)
    templates = {name for name in all_names if name.endswith("@.service")}
    unit_names = sorted(all_names - templates)

    properties: list[dict[str, str]] = []
    for start in range(0, len(unit_names), 100):
        command = _unit_properties_command(unit_names[start : start + 100])
        result = session.run(command, check=False)
        batch_properties = _parse_properties(result.stdout)
        if result.exit_status != 0:
            warnings.append("Some service states could not be read; shown as unknown")
        properties.extend(batch_properties)
        # Never silently drop services when show returns incomplete output.
        returned_names = {item["Id"] for item in batch_properties}
        returned_names.update(
            name for item in batch_properties for name in item.get("Names", "").split()
        )
        properties.extend(
            {"Id": name, "ActiveState": "unknown", "SubState": "unknown"}
            for name in unit_names[start : start + 100] if name not in returned_names
        )
    properties.extend(
        {"Id": name, "Description": "服务模板，具体运行状态请查看实例",
         "ActiveState": "template", "SubState": "not-instantiated"}
        for name in sorted(templates)
    )
    # Aliases (e.g. dbus-org.*) resolve to the same Id; display the actual unit once.
    properties = list({item["Id"]: item for item in properties}.values())

    listeners, port_warnings = _read_listeners(session)
    warnings.extend(port_warnings)
    pids = {listener.pid for listener in listeners if listener.pid is not None}
    pid_units = (
        _parse_cgroups(session.run(_cgroup_command(pids), check=False).stdout) if pids else {}
    )
    service_by_main_pid = {
        int(item["MainPID"]): item["Id"]
        for item in properties
        if item.get("MainPID", "0").isdigit() and int(item.get("MainPID", "0")) > 0
    }
    ports_by_service: dict[str, list[PortInfo]] = {}
    unmatched: list[PortInfo] = []
    known_units = {item["Id"] for item in properties}
    for listener in listeners:
        unit_name = pid_units.get(listener.pid) if listener.pid is not None else None
        if unit_name is None and listener.pid is not None:
            unit_name = service_by_main_pid.get(listener.pid)
        if unit_name in known_units:
            ports_by_service.setdefault(unit_name, []).append(listener)
        else:
            unmatched.append(listener)
    ports_by_service = {
        unit_name: _deduplicate_ports(ports) for unit_name, ports in ports_by_service.items()
    }

    services = [
        ServiceInfo(
            name=item["Id"],
            description=item.get("Description", ""),
            state=item.get("ActiveState", "unknown"),
            sub_state=item.get("SubState", "unknown"),
            startup_state=item.get("UnitFileState") or startup_states.get(item["Id"], "unknown"),
            auto_start=_auto_start(
                item.get("UnitFileState") or startup_states.get(item["Id"], "unknown")
            ),
            main_pid=(
                int(item["MainPID"])
                if item.get("MainPID", "0").isdigit() and int(item.get("MainPID", "0")) > 0
                else None
            ),
            ports=ports_by_service.get(item["Id"], []),
        )
        for item in properties
    ]
    services.sort(key=lambda service: service.name)
    return InventoryResult(
        init_system="systemd",
        collected_at=datetime.now(UTC),
        services=services,
        unmatched_listeners=unmatched,
        warnings=warnings,
    )


def _collect_sysv_inventory(session: SSHSession) -> InventoryResult:
    warnings = ["SysV port-to-service mapping is best effort"]
    status_result = session.run(
        "LC_ALL=C; for f in /etc/init.d/*; do "
        '[ -x "$f" ] || continue; s=${f##*/}; '
        'case "$s" in functions|halt|killall|single) continue;; esac; '
        "if command -v timeout >/dev/null 2>&1; then "
        'timeout 3 service "$s" status >/dev/null 2>&1; rc=$?; '
        'else service "$s" status >/dev/null 2>&1; rc=$?; fi; '
        'printf \'%s\\t%s\\n\' "$s" "$rc"; done',
        timeout=max(session.command_timeout, 120),
    )
    statuses = {}
    for line in status_result.stdout.splitlines():
        name, separator, code = line.partition("\t")
        if separator and code.isdigit():
            statuses[name] = int(code)
    running_names = sorted(name for name, code in statuses.items() if code == 0)
    if any(code not in {0, 1, 2, 3} for code in statuses.values()):
        warnings.append("Some SysV status commands timed out or returned unknown status")
    chkconfig = session.run("LC_ALL=C chkconfig --list 2>/dev/null", check=False)
    startup_states = _parse_chkconfig(chkconfig.stdout)
    if chkconfig.exit_status != 0:
        warnings.append("Could not read SysV startup states with chkconfig")

    listeners, port_warnings = _read_listeners(session)
    warnings.extend(port_warnings)
    ports_by_service: dict[str, list[PortInfo]] = {}
    unmatched: list[PortInfo] = []
    for listener in listeners:
        process = (listener.process or "").lower()
        matched = next(
            (
                name
                for name in running_names
                if process == name.lower() or process.startswith(f"{name.lower()}-")
            ),
            None,
        )
        if matched:
            ports_by_service.setdefault(matched, []).append(listener)
        else:
            unmatched.append(listener)
    ports_by_service = {
        service_name: _deduplicate_ports(ports) for service_name, ports in ports_by_service.items()
    }

    services = []
    for name in sorted(statuses):
        ports = ports_by_service.get(name, [])
        state = startup_states.get(name, "unknown")
        code = statuses[name]
        active_state, sub_state = (
            ("active", "running") if code == 0 else
            ("inactive", "dead") if code in {1, 2, 3} else
            ("unknown", "unknown")
        )
        services.append(
            ServiceInfo(
                name=name,
                description="",
                state=active_state,
                sub_state=sub_state,
                startup_state=state,
                auto_start=_auto_start(state),
                main_pid=next((port.pid for port in ports if port.pid is not None), None),
                ports=ports,
            )
        )
    return InventoryResult(
        init_system="sysv",
        collected_at=datetime.now(UTC),
        services=services,
        unmatched_listeners=unmatched,
        warnings=warnings,
    )


def collect_inventory(session: SSHSession) -> InventoryResult:
    from .docker_inventory import collect_docker_services

    probe = session.run(
        "command -v systemctl >/dev/null 2>&1 && test -d /run/systemd/system",
        check=False,
    )
    if probe.exit_status == 0:
        inventory = _collect_systemd_inventory(session)
    else:
        inventory = _collect_sysv_inventory(session)
    try:
        containers, warnings = collect_docker_services(session)
        inventory.services.extend(containers)
        inventory.warnings.extend(warnings)
    except InventoryError:
        inventory.warnings.append("Docker 扫描未完成，宿主机服务扫描结果仍保留")
    return inventory


def test_connection(session: SSHSession) -> tuple[str, str]:
    hostname = session.run("hostname", check=False).stdout.strip()
    os_result = session.run(
        "if [ -r /etc/os-release ]; then "
        ". /etc/os-release; printf '%s' \"${PRETTY_NAME:-$NAME}\"; "
        "elif [ -r /etc/redhat-release ]; then cat /etc/redhat-release; "
        "elif command -v lsb_release >/dev/null 2>&1; then lsb_release -ds; "
        "else uname -sr; fi",
        check=False,
    )
    return hostname or "unknown", os_result.stdout.strip() or "unknown"
