import os
import re
import telnetlib
from time import monotonic


PROMPT_PATTERNS = [
    re.compile(br"(?:^|[\r\n])[ \t]*<[^>\r\n]+>\s*$"),     # user view prompt
    re.compile(br"(?:^|[\r\n])[ \t]*\[[^\]\r\n]+\]\s*$"),  # system/interface view prompt
]

CONFIRM_PATTERNS = [
    re.compile(br"\[Y/N\]", re.IGNORECASE),
]


class H3CNatApplyError(RuntimeError):
    pass


class H3CResultUnknown(H3CNatApplyError):
    """The device may have applied the command. Do not retry or roll back blindly."""


def _telnet_enabled() -> bool:
    raw = os.getenv("H3C_FW_ENABLE_TELNET", "").strip().lower()
    if raw:
        return raw in {"1", "true", "yes", "on"}
    env = os.getenv("DJANGO_ENV", "development").strip().lower()
    return env not in {"prod", "production"}


def _write_line(tn: telnetlib.Telnet, line: str) -> None:
    tn.write((line + "\r\n").encode("utf-8"))


def _read_until_prompt(tn: telnetlib.Telnet, timeout: int | float = 8) -> str:
    idx, _, output = tn.expect(PROMPT_PATTERNS, timeout=timeout)
    if idx < 0:
        raise H3CNatApplyError("等待设备提示符超时。")
    return output.decode("utf-8", errors="replace")


def _read_with_optional_confirm(tn: telnetlib.Telnet, timeout: int | float = 12) -> str:
    deadline = monotonic() + timeout
    chunks = []
    for attempt in range(2):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        idx, _, output = tn.expect(CONFIRM_PATTERNS + PROMPT_PATTERNS, timeout=remaining)
        if idx < 0:
            break
        chunks.append(output.decode("utf-8", errors="replace"))
        _check_cli_error(chunks[-1])
        if idx >= len(CONFIRM_PATTERNS):
            if not chunks[-1].rstrip().endswith(">"):
                break
            return "".join(chunks)
        if not attempt:
            tn.write(b"Y\r\n")
    raise H3CNatApplyError("未收到保存完成回执。")


def _load_conn_config() -> dict:
    return {
        "host": os.getenv("H3C_FW_HOST", "").strip(),
        "port": int(os.getenv("H3C_FW_PORT", "23").strip() or "23"),
        "username": os.getenv("H3C_FW_USERNAME", "").strip(),
        "password": os.getenv("H3C_FW_PASSWORD", ""),
        "timeout": int(os.getenv("H3C_FW_TIMEOUT", "8").strip() or "8"),
    }


def _check_cli_error(text: str) -> None:
    lower = text.lower()
    if any(marker in lower for marker in (
        "error:", "invalid", "incomplete command", "unrecognized command", "wrong parameter",
        "ambiguous command", "failed", "permission denied", "does not exist", "not found",
        "not permitted", "access denied", "失败", "错误", "不存在",
    )):
        raise H3CNatApplyError("设备拒绝命令，请核对接口、规则及操作权限。")


def _build_nat_server_command(
    protocol: str,
    public_ip: str,
    public_port: str,
    private_ip: str,
    private_port: str,
    *,
    undo: bool,
) -> str:
    prefix = "undo nat server protocol" if undo else "nat server protocol"
    return (
        f"{prefix} {protocol.lower()} global {public_ip} {public_port} "
        f"inside {private_ip} {private_port}"
    )


def _execute_on_interface(interface: str, command: str) -> None:
    if not _telnet_enabled():
        raise H3CNatApplyError("H3C Telnet path is disabled by policy. Set H3C_FW_ENABLE_TELNET=true only in approved environment.")

    if any(char in interface + command for char in "\r\n\x00"):
        raise H3CNatApplyError("设备命令参数无效。")
    try:
        cfg = _load_conn_config()
    except ValueError as exc:
        raise H3CNatApplyError("设备连接参数无效。") from exc
    host = cfg["host"]
    port = cfg["port"]
    username = cfg["username"]
    password = cfg["password"]
    timeout = cfg["timeout"]

    if not host or not username or not password or not 1 <= port <= 65535 or timeout <= 0:
        raise H3CNatApplyError("H3C connection config is incomplete. Check H3C_FW_HOST/H3C_FW_USERNAME/H3C_FW_PASSWORD.")

    try:
        tn = telnetlib.Telnet(host, int(port), int(timeout))
    except OSError as exc:
        raise H3CNatApplyError(f"Unable to connect H3C telnet {host}:{port}: {exc}") from exc

    command_started = False
    try:
        for prompt, value in ((b"Username:", username), (b"Password:", password)):
            if not tn.read_until(prompt, timeout=timeout).endswith(prompt):
                raise H3CNatApplyError("设备登录提示超时。")
            _write_line(tn, value)
        _check_cli_error(_read_until_prompt(tn, timeout))
        _write_line(tn, "screen-length disable")
        _read_until_prompt(tn, timeout)
        for line in ("sys", f"interface {interface}"):
            _write_line(tn, line)
            reply = _read_until_prompt(tn, timeout)
            _check_cli_error(reply)
            if not reply.rstrip().endswith("]"):
                raise H3CNatApplyError("未进入设备配置视图。")

        command_started = True
        _write_line(tn, command)
        out = _read_until_prompt(tn, timeout)
        if not out.rstrip().endswith("]"):
            raise H3CNatApplyError("未收到接口视图回执。")
        command_started = False
        _check_cli_error(out)
        command_started = True
        _write_line(tn, "return")
        user_view = _read_until_prompt(tn, timeout)
        _check_cli_error(user_view)
        if not user_view.rstrip().endswith(">"):
            raise H3CNatApplyError("未返回用户视图。")
        _write_line(tn, "save force")
        _read_with_optional_confirm(tn, timeout=max(30, timeout))
    except (EOFError, OSError, H3CNatApplyError) as exc:
        if command_started:
            raise H3CResultUnknown("设备执行或保存结果未确认，请先核对设备配置，勿重复提交。") from exc
        if isinstance(exc, H3CNatApplyError):
            raise
        raise H3CNatApplyError("设备连接中断，未下发规则。") from exc
    finally:
        try:
            tn.close()
        except Exception:
            pass


def apply_h3c_nat_mapping(
    interface: str,
    protocol: str,
    public_ip: str,
    public_port: str,
    private_ip: str,
    private_port: str,
) -> None:
    cmd = _build_nat_server_command(
        protocol=protocol,
        public_ip=public_ip,
        public_port=public_port,
        private_ip=private_ip,
        private_port=private_port,
        undo=False,
    )
    _execute_on_interface(interface, cmd)


def remove_h3c_nat_mapping(
    interface: str,
    protocol: str,
    public_ip: str,
    public_port: str,
    private_ip: str,
    private_port: str,
) -> None:
    cmd = _build_nat_server_command(
        protocol=protocol,
        public_ip=public_ip,
        public_port=public_port,
        private_ip=private_ip,
        private_port=private_port,
        undo=True,
    )
    _execute_on_interface(interface, cmd)
