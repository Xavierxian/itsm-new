import logging
import os
import re
import telnetlib
import time
from dataclasses import dataclass
from typing import Iterable

from django.db import DatabaseError, connection, transaction

from logs.utils import log_resource_change_by_type
from mappings.models import PortMapping


logger = logging.getLogger(__name__)

NAT_LINE_RE = re.compile(
    r"^\s*nat\s+server\s+protocol\s+(\S+)\s+global\s+(\d{1,3}(?:\.\d{1,3}){3})\s+(\S+)\s+inside\s+(\d{1,3}(?:\.\d{1,3}){3})\s+(\S+)\s*$",
    re.IGNORECASE,
)
ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-9;?]*[ -/]*[@-~]")
INTERFACE_LINE_RE = re.compile(r"^\s*Interface:\s*([^,]+),\s*Protocol:\s*(.+?)\s*$", re.IGNORECASE)
GLOBAL_LINE_RE = re.compile(r"^\s*Global:\s*(\d{1,3}(?:\.\d{1,3}){3})\s*:\s*(\S+)\s*$", re.IGNORECASE)
LOCAL_LINE_RE = re.compile(r"^\s*Local\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})\s*:\s*(\S+)\s*$", re.IGNORECASE)

PROMPT_PATTERNS = [
    re.compile(br"(?:^|[\r\n])[ \t]*<[^>\r\n]+>\s*$"),     # user view prompt
    re.compile(br"(?:^|[\r\n])[ \t]*\[[^\]\r\n]+\]\s*$"),  # system view prompt
]

MORE_PATTERNS = [
    re.compile(br"-+\s*More\s*-+", re.IGNORECASE),
]


class H3CNatSyncError(RuntimeError):
    pass


def _telnet_enabled() -> bool:
    raw = os.getenv("H3C_FW_ENABLE_TELNET", "").strip().lower()
    if raw:
        return raw in {"1", "true", "yes", "on"}
    env = os.getenv("DJANGO_ENV", "development").strip().lower()
    return env not in {"prod", "production"}


@dataclass
class _NatEntry:
    interface: str
    protocol: str
    public_ip: str
    public_port: str
    private_ip: str
    private_port: str


def _decode_bytes(raw: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _normalize_cli_text(text: str) -> str:
    # Remove ANSI control sequences / cursor control artifacts and normalize line endings.
    text = ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r", "")
    text = text.replace("\x08", "")
    return text


def _write_line(tn: telnetlib.Telnet, line: str) -> None:
    tn.write((line + "\r\n").encode("utf-8"))


def _expect_prompt(tn: telnetlib.Telnet, timeout: int | float = 6) -> bytes:
    idx, match, _ = tn.expect(PROMPT_PATTERNS, timeout=timeout)
    if idx < 0:
        raise H3CNatSyncError("等待设备提示符超时，已停止同步。")
    return match.group().strip()


def _run_command_capture(tn, command, prompt, timeout):
    # A pause between packets is not proof that the entire snapshot arrived.
    end = re.compile(br"(?:^|[\r\n])[ \t]*" + re.escape(prompt) + br"\s*$")
    deadline = time.monotonic() + timeout
    chunks = []
    _write_line(tn, command)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise H3CNatSyncError("读取映射超时，未收到完整结果。")
        idx, match, data = tn.expect([end, *MORE_PATTERNS], timeout=remaining)
        if idx < 0:
            raise H3CNatSyncError("设备返回不完整，未更新本地映射。")
        chunks.append(data if idx == 0 else data[:match.start()])
        if idx == 0:
            return b"".join(chunks)
        tn.write(b" ")


def _parse_nat_entries(interface: str, text: str) -> list[_NatEntry]:
    entries: list[_NatEntry] = []
    normalized = _normalize_cli_text(text)
    for raw in normalized.splitlines():
        m = NAT_LINE_RE.match(raw.strip())
        if not m:
            continue
        protocol, public_ip, public_port_raw, private_ip, private_port = m.groups()
        public_port = public_port_raw.strip()

        protocol_value = protocol.upper() if protocol.isalpha() else protocol
        entries.append(
            _NatEntry(
                interface=interface,
                protocol=protocol_value,
                public_ip=public_ip,
                public_port=public_port,
                private_ip=private_ip,
                private_port=private_port,
            )
        )
    return entries


def _normalize_protocol(raw: str) -> str:
    lower = raw.strip().lower()
    if "tcp" in lower:
        return "TCP"
    if "udp" in lower:
        return "UDP"
    return raw.strip().upper() if raw.strip().isalpha() else raw.strip()


def _normalize_interface_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]", "", raw.strip().lower())


def _parse_display_nat_server_entries(text: str, include_interfaces: set[str] | None = None) -> tuple[list[_NatEntry], dict]:
    entries: list[_NatEntry] = []
    parse_meta = {
        "blocks_total": 0,
        "blocks_by_interface": {},
    }
    include_keys = {_normalize_interface_key(item) for item in include_interfaces} if include_interfaces else None
    pending = False
    current_interface: str | None = None
    current_protocol: str | None = None
    global_ip: str | None = None
    global_port_raw: str | None = None

    for raw in _normalize_cli_text(text).splitlines():
        line = raw.strip()
        if not line:
            continue

        m_iface = INTERFACE_LINE_RE.match(line)
        if m_iface:
            if pending:
                raise H3CNatSyncError("存在不完整的映射记录，已保留原有数据。")
            current_interface = m_iface.group(1).strip()
            pending = not include_keys or _normalize_interface_key(current_interface) in include_keys
            current_protocol = _normalize_protocol(m_iface.group(2))
            global_ip = None
            global_port_raw = None
            continue

        m_global = GLOBAL_LINE_RE.match(line)
        if m_global and current_interface:
            global_ip = m_global.group(1).strip()
            global_port_raw = m_global.group(2).strip()
            continue

        m_local = LOCAL_LINE_RE.match(line)
        if m_local and current_interface and current_protocol and global_ip and global_port_raw:
            pending = False
            parse_meta["blocks_total"] += 1
            parse_meta["blocks_by_interface"][current_interface] = parse_meta["blocks_by_interface"].get(current_interface, 0) + 1
            if include_keys and _normalize_interface_key(current_interface) not in include_keys:
                continue
            public_port = global_port_raw.strip()
            private_ip = m_local.group(1).strip()
            private_port = m_local.group(2).strip()
            entries.append(
                _NatEntry(
                    interface=current_interface,
                    protocol=current_protocol,
                    public_ip=global_ip,
                    public_port=public_port,
                    private_ip=private_ip,
                    private_port=private_port,
                )
            )
    if pending:
        raise H3CNatSyncError("最后一条映射记录不完整，已保留原有数据。")
    return entries, parse_meta


def _load_sync_config_from_env() -> dict:
    interfaces = [item.strip() for item in os.getenv("H3C_FW_INTERFACES", "").split(",") if item.strip()]
    return {
        "host": os.getenv("H3C_FW_HOST", "").strip(),
        "port": int(os.getenv("H3C_FW_PORT", "23").strip() or "23"),
        "username": os.getenv("H3C_FW_USERNAME", "").strip(),
        "password": os.getenv("H3C_FW_PASSWORD", ""),
        "timeout": int(os.getenv("H3C_FW_TIMEOUT", "8").strip() or "8"),
        "command_timeout": int(os.getenv("H3C_FW_COMMAND_TIMEOUT", "90").strip() or "90"),
        "interfaces": interfaces,
    }


def _try_disable_paging(tn: telnetlib.Telnet) -> None:
    # H3C variants may accept one of these commands.
    for cmd in ("screen-length disable", "screen-length 0 temporary"):
        _write_line(tn, cmd)
        idx, _, output = tn.expect(PROMPT_PATTERNS, timeout=2)
        if idx < 0:
            raise H3CNatSyncError("设备分页设置响应超时。")
        if b"%" not in output and b"error" not in output.lower():
            break


def _read_snapshot(host, port, username, password, interfaces, timeout, command_timeout):
    try:
        tn = telnetlib.Telnet(host, port, timeout)
        try:
            for marker, value in ((b"Username:", username), (b"Password:", password)):
                if not tn.read_until(marker, timeout=timeout).endswith(marker):
                    raise H3CNatSyncError("设备登录提示超时，已停止同步。")
                _write_line(tn, value)
            _expect_prompt(tn, timeout)
            _try_disable_paging(tn)
            _write_line(tn, "sys")
            _expect_prompt(tn, timeout)
            _write_line(tn, f"interface {interfaces[0]}")
            prompt = _expect_prompt(tn, timeout)
            raw = _run_command_capture(tn, "display nat server", prompt, command_timeout)
            if not re.search(br"(?im)^\s*Interface:", raw):
                raw = _run_command_capture(tn, "dis nat server", prompt, command_timeout)
            return raw
        finally:
            # Do not wait for another CLI round trip or hold the socket during SQL.
            try:
                tn.close()
            except OSError as exc:
                logger.warning("H3C session close failed: %s", type(exc).__name__)
                raise H3CNatSyncError("设备连接关闭异常，已停止同步。") from exc
    except (EOFError, OSError) as exc:
        raise H3CNatSyncError("设备连接失败、超时或意外中断，未更新本地映射。") from exc


def _clear_nat_mappings_table():
    # TRUNCATE implicitly commits on MySQL. Keep DELETE and INSERT in one transaction.
    table = connection.ops.quote_name(PortMapping._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"DELETE FROM {table}")
        return cursor.rowcount


def sync_h3c_nat_mappings(
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
    interfaces: Iterable[str] | None = None,
    timeout: int | None = None,
    *,
    expected_removed: dict | None = None,
) -> dict:
    if not _telnet_enabled():
        raise H3CNatSyncError("H3C Telnet sync path is disabled by policy. Set H3C_FW_ENABLE_TELNET=true only in approved environment.")

    try:
        cfg = _load_sync_config_from_env()
    except ValueError as exc:
        raise H3CNatSyncError("设备端口或超时配置无效。") from exc
    host = host if host is not None else cfg["host"]
    port = port if port is not None else cfg["port"]
    username = username if username is not None else cfg["username"]
    password = password if password is not None else cfg["password"]
    timeout = timeout if timeout is not None else cfg["timeout"]
    command_timeout = cfg["command_timeout"]
    interfaces = list(interfaces) if interfaces is not None else list(cfg["interfaces"])

    if not host or not username or not password or not interfaces:
        raise H3CNatSyncError(
            "H3C sync config is incomplete. Check H3C_FW_HOST/H3C_FW_USERNAME/H3C_FW_PASSWORD/H3C_FW_INTERFACES."
        )

    if not 1 <= port <= 65535:
        raise H3CNatSyncError("设备端口配置无效。")
    if timeout <= 0 or command_timeout <= 0:
        raise H3CNatSyncError("设备连接和读取超时必须为正数。")
    raw = _read_snapshot(host, int(port), username, password, interfaces, timeout, command_timeout)
    all_entries, parse_meta = _parse_display_nat_server_entries(_decode_bytes(raw), include_interfaces=set(interfaces))

    # De-duplicate entries by unique key.
    uniq: dict[tuple, _NatEntry] = {}
    for item in all_entries:
        key = (item.interface, item.protocol, item.public_ip, item.public_port, item.private_ip, item.private_port)
        uniq[key] = item
    normalized_entries = list(uniq.values())

    interface_counts: dict[str, int] = {}
    normalized_counts: dict[str, int] = {}
    for item in normalized_entries:
        key = _normalize_interface_key(item.interface)
        normalized_counts[key] = normalized_counts.get(key, 0) + 1
    for iface in interfaces:
        interface_counts[iface] = normalized_counts.get(_normalize_interface_key(iface), 0)

    if not normalized_entries:
        raise H3CNatSyncError("未解析到配置接口的映射记录，已保留原有数据。")

    if expected_removed:
        iface = _normalize_interface_key(expected_removed["interface"])
        if iface not in normalized_counts:
            raise H3CNatSyncError("回拉未包含目标接口的记录，无法确认删除，已保留原有数据。")
        for item in normalized_entries:
            if (_normalize_interface_key(item.interface) == iface
                    and _normalize_protocol(item.protocol) == _normalize_protocol(expected_removed["protocol"])
                    and item.public_ip == expected_removed["public_ip"]
                    and item.public_port == expected_removed["public_port"]):
                raise H3CNatSyncError("回拉仍存在相同公网端点的规则，请核对设备配置。")

    try:
        with transaction.atomic():
            cleared_count = _clear_nat_mappings_table()
            PortMapping.objects.bulk_create(
                [
                    PortMapping(
                        interface=item.interface,
                        protocol=item.protocol,
                        public_ip=item.public_ip,
                        public_port=item.public_port,
                        private_ip=item.private_ip,
                        private_port=item.private_port,
                    )
                    for item in normalized_entries
                ],
                batch_size=500,
            )

            log_resource_change_by_type(
                resource_type=PortMapping._meta.label,
                resource_id=f"table:{PortMapping._meta.db_table}",
                action="updated",
                before_snapshot={"name": "端口映射同步", "count": cleared_count},
                after_snapshot={"name": "端口映射同步", "count": len(normalized_entries)},
                changed_fields=["count"] if cleared_count != len(normalized_entries) else [],
            )
    except DatabaseError as exc:
        raise H3CNatSyncError("同步写入失败，请检查数据库和同步日志。") from exc

    return {
        "total": len(normalized_entries),
        "cleared": cleared_count,
        "interfaces": interfaces,
        "interface_counts": interface_counts,
        "parse_meta": parse_meta,
    }
