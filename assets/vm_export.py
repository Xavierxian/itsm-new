from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


EXPORT_INTERFACE = "GigabitEthernet0/2"
# Explicit allowlist shared by the database projection and workbook columns.
VM_FIELDS = {
    "vm_ip": ("虚拟机IP", 18), "host_ip": ("宿主机IP", 18),
    "environment": ("环境", 12), "in_use": ("状态", 12),
    "os_name": ("操作系统", 16), "os_version": ("系统版本", 14),
    "cpu": ("CPU（核）", 13), "memory": ("内存（GB）", 14), "disk": ("硬盘（GB）", 14),
    "applicant": ("申请人", 14), "department": ("部门", 24), "purpose": ("用途", 42),
    "open_date": ("开通日期", 15), "end_date": ("结束日期", 15),
}
MAPPING_FIELDS = {
    "interface": ("网络接口", 24), "protocol": ("协议", 12),
    "public_ip": ("公网IP", 18), "public_port": ("公网端口", 15),
    "private_ip": ("内网IP", 18), "private_port": ("内网端口", 15),
}


def export_workbook(machines, include_details):
    book = Workbook()
    sheet = book.active
    sheet.title = "虚拟机资产"
    columns = [*VM_FIELDS.values(), (f"外网映射（{EXPORT_INTERFACE}）", 34)]
    if include_details:
        columns.extend(MAPPING_FIELDS.values())
    sheet.freeze_panes = "B2"
    sheet.row_dimensions[1].height = 24
    for index, (title, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        cell = sheet.cell(1, index, title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="245495")
        cell.alignment = Alignment(vertical="center")

    row = 1
    for vm in machines:
        values = [vm.in_use_label if key == "in_use" else getattr(vm, key) for key in VM_FIELDS]
        values.append("是" if vm.has_external_mapping else "否")
        for mapping in vm.external_mappings or [{}]:
            row += 1
            details = [mapping.get(key) for key in MAPPING_FIELDS] if include_details else []
            for col, value in enumerate(values + details, 1):
                cell = sheet.cell(row, col)
                if isinstance(value, str):
                    cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
                    cell.data_type = "s"  # Even strings starting with = are literal text.
                else:
                    cell.value = value
    sheet.auto_filter.ref = sheet.dimensions
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    filename = f"虚拟机资产-{timezone.localdate():%Y%m%d}.xlsx"
    response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    book.save(response)
    return response
