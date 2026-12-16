from django import template

register = template.Library()

# Order fields within a section without changing the underlying form or validation.
SECTIONS = {
    "QualificationManagementForm": [
        ("资质信息", "qualification_name qualification_category status belong_entity belong_department manager"),
        ("采购与有效期", "supplier_name cost expire_date"),
        ("账号与用途", "account password usage remark"),
    ],
    "VirtualMachineForm": [
        ("主机与系统", "vm_ip host_ip environment os_name os_version in_use"),
        ("资源配置", "cpu memory disk"),
        ("远程访问", "login_name remote_port boot_password"),
        ("使用信息", "applicant department open_date end_date purpose"),
    ],
    "PhysicalHostForm": [
        ("设备信息", "server_ip model_name department purchase_channel purchase_date"),
        ("容量与使用情况", "memory memory_used memory_remaining disk disk_used disk_remaining disk_type remaining_capacity"),
        ("访问与用途", "port login_password purpose"),
    ],
    "NamespaceForm": [
        ("命名空间", "namespace_name space_owner request_department space_contact service_engineer disabled"),
        ("使用期限", "open_date expiry_date purpose"),
    ],
    "PurchaseDetailManageForm": [("采购明细", "create_time cost_amount expire_date remark")],
    "PortMappingForm": [
        ("网络配置", "interface protocol"),
        ("公网入口", "public_ip public_port"),
        ("内网目标", "private_ip private_port"),
    ],
    "DomainMappingForm": [("解析记录", "domain record_type target"), ("管理信息", "environment owner status description")],
    "UserForm": [
        ("账号信息", "username full_name password email phone_number status"),
        ("角色与访问权限", "is_staff roles"),
    ],
    "ModuleForm": [
        ("模块信息", "md_code md_name md_state md_productid md_productcode md_ispoint md_price md_remark"),
        ("创建与修改", "md_create_user md_create_id md_create_date md_modify_user md_modify_id md_modify_date"),
        ("禁用信息", "md_forbit_user md_forbit_id md_forbit_date"),
    ],
    "AuthorizationRecordForm": [
        ("授权信息", "OD_SERIAL_NUMBER OD_CONTRACT_NUMBER OD_BMPID AutoAuthFlag CreateTime Remark"),
        ("处理结果", "AutoAuthHandleTime AutoAuthHandleResult AutoAuthHandleResultDesc"),
    ],
}


@register.filter
def editor_sections(form):
    remaining = {field.name: field for field in form.visible_fields()}
    remaining.pop("direct_permissions", None)
    sections = []
    for title, names in SECTIONS.get(type(form).__name__, ()):
        fields = [remaining.pop(name) for name in names.split() if name in remaining]
        if fields:
            sections.append((title, fields))
    if remaining:
        sections.append(("其他信息" if sections else "基本信息", list(remaining.values())))
    return sections
