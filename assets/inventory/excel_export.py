from __future__ import annotations

from datetime import datetime
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .schemas import BatchInventoryJobSummary, BatchInventoryRow
from .service_state import STATUS_LABELS

ACCENT = "0F766E"
ACCENT_DARK = "115E59"
TEXT = "17201E"
MUTED = "60706B"
LINE = "DCE4E1"
SURFACE_ALT = "F5F8F7"
SUCCESS_FILL = "E4F4EC"
SUCCESS_TEXT = "17683F"
DANGER_FILL = "FCE8E6"
DANGER_TEXT = "A52A22"
WARNING_FILL = "FFF4D6"
WARNING_TEXT = "805004"
INFO_FILL = "E8F1FB"
INFO_TEXT = "245A86"

INVENTORY_HEADERS = (
    "资产ID",
    "虚拟机IP",
    "申请人",
    "操作系统",
    "系统版本",
    "记录类型",
    "服务/进程",
    "服务描述",
    "运行状态",
    "自启动状态",
    "是否自启动",
    "监听端口",
    "端口号",
    "风险等级",
    "智能风险判定",
    "扫描结果",
    "错误信息",
)


def _safe_text(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@")):
        text = f"'{text}"
    return text[:32767]


def _excel_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def _ports_text(row: BatchInventoryRow) -> str:
    text = ", ".join(
        f"{port.address}:{port.port}/{port.protocol}"
        + (f" ({port.process})" if port.process else "")
        for port in row.ports
    )
    if row.row_type == "container":
        text = "容器内监听：" + (text or "未采集到")
        mappings = ", ".join(
            f"{port.host_address}:{port.host_port} → {port.container_port}/{port.protocol}"
            for port in row.published_ports
        )
        text += "；宿主机映射：" + (mappings or "无")
    return text


def _port_numbers_text(row: BatchInventoryRow) -> str:
    numbers = sorted({port.port for port in row.ports})
    return ", ".join(str(port) for port in numbers) or "--"


def _record_type(row: BatchInventoryRow) -> str:
    return {"service": "已注册服务", "listener": "监听进程", "container": "Docker 容器",
            "host": "主机"}[row.row_type]


def _auto_start_text(value: bool | None) -> str:
    if value is True:
        return "是"
    if value is False:
        return "否"
    return "无法判断"


def _risk_level_text(level: str) -> str:
    return {
        "high": "高风险",
        "medium": "中风险",
        "low": "低风险",
        "none": "未发现",
        "unknown": "未判断",
    }.get(level, "未判断")


def _style_header(sheet: Any, row_number: int, columns: int) -> None:
    fill = PatternFill("solid", fgColor=ACCENT_DARK)
    border = Border(bottom=Side(style="thin", color=ACCENT_DARK))
    for cell in sheet[row_number][:columns]:
        cell.fill = fill
        cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center")
        cell.border = border
    sheet.row_dimensions[row_number].height = 24


def _build_inventory_sheet(
    workbook: Workbook,
    summary: BatchInventoryJobSummary,
    rows: list[BatchInventoryRow],
    exported_at: datetime,
    applicants: dict[int, str | None],
) -> None:
    sheet = workbook.active
    sheet.title = "服务清单"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 90

    sheet["A2"] = "Linux 全量服务清单"
    sheet["A2"].font = Font(name="Arial", size=16, bold=True, color=TEXT)
    sheet["A3"] = _safe_text(
        f"任务 {summary.job_id} | 导出时间 {exported_at:%Y-%m-%d %H:%M:%S} | 共 {len(rows):,} 条"
    )
    sheet["A3"].font = Font(name="Arial", size=9, color=MUTED)

    for column, header in enumerate(INVENTORY_HEADERS, start=1):
        sheet.cell(row=4, column=column, value=header)
    _style_header(sheet, 4, len(INVENTORY_HEADERS))

    thin_bottom = Border(bottom=Side(style="hair", color=LINE))
    for row_number, row in enumerate(rows, start=5):
        values = (
            _safe_text(row.asset_id),
            _safe_text(row.vm_ip),
            _safe_text(applicants.get(row.asset_id) or "未填写"),
            _safe_text(row.operating_system),
            _safe_text(row.system_version),
            _record_type(row),
            _safe_text(row.service_name),
            _safe_text(row.description),
            STATUS_LABELS[row.runtime_status],
            _safe_text(row.startup_state),
            _auto_start_text(row.auto_start),
            _safe_text(_ports_text(row)),
            _port_numbers_text(row),
            _risk_level_text(row.risk_level),
            _safe_text(row.risk_reason),
            "成功" if row.scan_status == "success" else "失败",
            _safe_text(row.error),
        )
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.font = Font(name="Arial", size=10, color=TEXT)
            cell.alignment = Alignment(
                vertical="top",
                wrap_text=column in {3, 8, 12, 15, 17},
            )
            cell.border = thin_bottom
            if row_number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=SURFACE_ALT)

        auto_cell = sheet.cell(row=row_number, column=11)
        if row.auto_start is True:
            auto_cell.fill = PatternFill("solid", fgColor=SUCCESS_FILL)
            auto_cell.font = Font(name="Arial", size=10, color=SUCCESS_TEXT)
        elif row.auto_start is False:
            auto_cell.fill = PatternFill("solid", fgColor=WARNING_FILL)
            auto_cell.font = Font(name="Arial", size=10, color=WARNING_TEXT)

        risk_cell = sheet.cell(row=row_number, column=14)
        if row.risk_level == "high":
            risk_cell.fill = PatternFill("solid", fgColor=DANGER_FILL)
            risk_cell.font = Font(name="Arial", size=10, color=DANGER_TEXT, bold=True)
        elif row.risk_level == "medium":
            risk_cell.fill = PatternFill("solid", fgColor=WARNING_FILL)
            risk_cell.font = Font(name="Arial", size=10, color=WARNING_TEXT, bold=True)
        elif row.risk_level == "low":
            risk_cell.fill = PatternFill("solid", fgColor=INFO_FILL)
            risk_cell.font = Font(name="Arial", size=10, color=INFO_TEXT)
        elif row.risk_level == "none":
            risk_cell.fill = PatternFill("solid", fgColor=SUCCESS_FILL)
            risk_cell.font = Font(name="Arial", size=10, color=SUCCESS_TEXT)

        result_cell = sheet.cell(row=row_number, column=16)
        if row.scan_status == "success":
            result_cell.fill = PatternFill("solid", fgColor=SUCCESS_FILL)
            result_cell.font = Font(name="Arial", size=10, color=SUCCESS_TEXT)
        else:
            result_cell.fill = PatternFill("solid", fgColor=DANGER_FILL)
            result_cell.font = Font(name="Arial", size=10, color=DANGER_TEXT, bold=True)
        sheet.row_dimensions[row_number].height = 30

    widths = (12, 17, 18, 16, 13, 15, 30, 34, 15, 16, 14, 48, 14, 12, 52, 12, 42)
    for column, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width

    last_row = max(sheet.max_row, 4)
    sheet.auto_filter.ref = f"A4:Q{last_row}"
    sheet.freeze_panes = "D5"
    sheet.print_title_rows = "1:4"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True


def _build_summary_sheet(
    workbook: Workbook,
    summary: BatchInventoryJobSummary,
    row_count: int,
    exported_at: datetime,
    filters: dict[str, str],
) -> None:
    sheet = workbook.create_sheet("扫描摘要")
    sheet.sheet_view.showGridLines = False
    sheet["A2"] = "扫描与导出摘要"
    sheet["A2"].font = Font(name="Arial", size=16, bold=True, color=TEXT)

    filter_text = "；".join(f"{key}：{value}" for key, value in filters.items() if value)
    values: tuple[tuple[str, Any], ...] = (
        ("任务 ID", _safe_text(summary.job_id)),
        ("任务状态", "已完成" if summary.status == "completed" else summary.status),
        ("任务创建时间", _excel_datetime(summary.created_at)),
        ("扫描开始时间", _excel_datetime(summary.started_at)),
        ("扫描完成时间", _excel_datetime(summary.completed_at)),
        ("导出时间", exported_at),
        ("主机总数", summary.total_hosts),
        ("已完成主机", summary.completed_hosts),
        ("成功主机", summary.successful_hosts),
        ("失败主机", summary.failed_hosts),
        ("任务清单记录", summary.row_count),
        ("风险项", summary.risk_row_count),
        ("高风险", summary.high_risk_count),
        ("中风险", summary.medium_risk_count),
        ("低风险", summary.low_risk_count),
        ("未判断", summary.unknown_risk_count),
        ("导出记录", row_count),
        ("导出筛选", filter_text or "全部记录"),
    )
    for row_number, (label, value) in enumerate(values, start=4):
        label_cell = sheet.cell(row=row_number, column=1, value=label)
        value_cell = sheet.cell(row=row_number, column=2, value=value)
        label_cell.font = Font(name="Arial", size=10, bold=True, color=TEXT)
        label_cell.fill = PatternFill("solid", fgColor=SURFACE_ALT)
        value_cell.font = Font(name="Arial", size=10, color=TEXT)
        value_cell.alignment = Alignment(vertical="top", wrap_text=True)
        for cell in (label_cell, value_cell):
            cell.border = Border(bottom=Side(style="thin", color=LINE))
        if isinstance(value, datetime):
            value_cell.number_format = "yyyy-mm-dd hh:mm:ss"
        sheet.row_dimensions[row_number].height = 24

    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 72
    sheet.freeze_panes = "A4"


def build_inventory_workbook(
    summary: BatchInventoryJobSummary,
    rows: list[BatchInventoryRow],
    *,
    filters: dict[str, str],
    applicants: dict[int, str | None] | None = None,
) -> bytes:
    exported_at = datetime.now().astimezone().replace(tzinfo=None)
    workbook = Workbook()
    workbook.properties.title = "Linux 全量服务清单"
    workbook.properties.subject = "运行服务、监听端口与自启动状态"
    workbook.properties.creator = "服务扫描"

    _build_inventory_sheet(workbook, summary, rows, exported_at, applicants or {})
    _build_summary_sheet(workbook, summary, len(rows), exported_at, filters)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
