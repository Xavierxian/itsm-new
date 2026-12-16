"""Shared runtime status for the API, filters, and exports."""

from typing import Literal

RuntimeStatus = Literal[
    "running", "listening", "stopped", "failed", "exited", "starting",
    "stopping", "template", "unknown",
]

STATUS_LABELS = {
    "running": "运行中",
    "listening": "运行中（监听）",
    "stopped": "已停止",
    "failed": "启动失败",
    "exited": "已执行退出",
    "starting": "启动中",
    "stopping": "停止中",
    "template": "服务模板",
    "unknown": "状态未知",
}


def runtime_status(state: str | None, sub_state: str | None) -> RuntimeStatus:
    if state == "failed" or sub_state == "failed":
        return "failed"
    if state == "template":
        return "template"
    if state == "activating":
        return "starting"
    if state == "deactivating":
        return "stopping"
    if sub_state == "listening":
        return "listening"
    if state == "active" and sub_state == "running":
        return "running"
    if state == "active" and sub_state == "exited":
        return "exited"
    if state == "inactive":
        return "stopped"
    return "unknown"
