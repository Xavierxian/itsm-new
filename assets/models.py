from math import ceil, isfinite

from django.db import models
from django.utils import timezone

from core.secret_store import MASKED_SECRET_PLACEHOLDER, get_instance_secret


class AssetEnvironmentChoices(models.TextChoices):
    PROD = "prod", "生产"
    STAGING = "staging", "预发"
    TEST = "test", "测试"
    DEV = "dev", "开发"


class VirtualMachine(models.Model):
    id = models.AutoField(primary_key=True, verbose_name="ID")
    host_ip = models.CharField(max_length=15, blank=True, null=True, db_column="主机IP", verbose_name="主机IP")
    vm_ip = models.CharField(max_length=15, blank=True, null=True, db_column="虚拟机IP", verbose_name="虚拟机IP")
    os_name = models.CharField(max_length=50, blank=True, null=True, db_column="操作系统", verbose_name="操作系统")
    os_version = models.CharField(max_length=10, blank=True, null=True, db_column="系统版本", verbose_name="系统版本")
    login_name = models.CharField(max_length=50, blank=True, null=True, db_column="登录名", verbose_name="登录名")
    remote_port = models.IntegerField(blank=True, null=True, db_column="远程端口", verbose_name="远程端口")
    boot_password = models.CharField(max_length=255, blank=True, null=True, db_column="开机密码", verbose_name="开机密码")
    cpu = models.IntegerField(blank=True, null=True, db_column="CPU", verbose_name="CPU")
    memory = models.IntegerField(blank=True, null=True, db_column="内存", verbose_name="内存")
    disk = models.IntegerField(blank=True, null=True, db_column="硬盘", verbose_name="硬盘")
    applicant = models.CharField(max_length=50, blank=True, null=True, db_column="申请人", verbose_name="申请人")
    department = models.CharField(max_length=50, blank=True, null=True, db_column="部门", verbose_name="部门")
    purpose = models.CharField(max_length=255, blank=True, null=True, db_column="用途", verbose_name="用途")
    environment = models.CharField(max_length=50, blank=True, null=True, db_column="环境", verbose_name="环境")
    open_date = models.DateField(blank=True, null=True, db_column="开通日期", verbose_name="开通日期")
    in_use = models.CharField(max_length=5, blank=True, null=True, db_column="是否在用", verbose_name="是否在用")
    end_date = models.DateField(blank=True, null=True, db_column="结束日期", verbose_name="结束日期")

    class Meta:
        managed = False
        db_table = "assets"
        ordering = ["-id"]
        verbose_name = "虚拟机资产"
        verbose_name_plural = "虚拟机资产"

    def __str__(self):
        return self.vm_ip or self.host_ip or f"资产-{self.pk}"

    @property
    def os_summary(self):
        os_name = (self.os_name or "").strip()
        os_version = (self.os_version or "").strip()
        if os_name and os_version:
            return f"{os_name} {os_version}"
        return os_name or os_version or "-"

    @property
    def spec_summary(self):
        cpu = "-" if self.cpu is None else str(self.cpu)
        memory = "-" if self.memory is None else str(self.memory)
        disk = "-" if self.disk is None else str(self.disk)
        return f"CPU {cpu} / 内存 {memory} / 硬盘 {disk}"

    @property
    def spec_compact(self):
        cpu = "-" if self.cpu is None else str(self.cpu)
        memory = "-" if self.memory is None else str(self.memory)
        disk = "-" if self.disk is None else str(self.disk)
        return f"{cpu}核/{memory}GB/{disk}GB"

    @property
    def owner_summary(self):
        applicant = (self.applicant or "").strip()
        department = (self.department or "").strip()
        if applicant and department:
            return f"{applicant} / {department}"
        return applicant or department or "-"

    @property
    def environment_label(self):
        value = (self.environment or "").strip()
        normalized = value.lower()
        if normalized in {"正式", "prod", "production"}:
            return "正式"
        if normalized in {"测试", "test"}:
            return "测试"
        return value or "-"

    @property
    def period_summary(self):
        open_date = self.open_date.strftime("%Y-%m-%d") if self.open_date else "-"
        end_date = self.end_date.strftime("%Y-%m-%d") if self.end_date else "-"
        return f"{open_date} ~ {end_date}"

    @property
    def in_use_label(self):
        value = (self.in_use or "").strip().lower()
        if value in {"是", "y", "yes", "1", "true", "在用", "启用", "enabled"}:
            return "在用"
        if value in {"否", "n", "no", "0", "false", "停用", "禁用", "disabled"}:
            return "停用"
        return (self.in_use or "-").strip() or "-"

    @property
    def in_use_tone(self):
        if self.in_use_label == "在用":
            return "success"
        if self.in_use_label == "停用":
            return "danger"
        return "neutral"

    @property
    def boot_password_plaintext(self):
        secret = get_instance_secret(self, "boot_password")
        if secret:
            return secret
        legacy_value = (self.boot_password or "").strip()
        if legacy_value and legacy_value != MASKED_SECRET_PLACEHOLDER:
            return legacy_value
        return ""


class XenGuestLink(models.Model):
    asset = models.OneToOneField(VirtualMachine, on_delete=models.CASCADE, primary_key=True)
    uuid = models.CharField(max_length=36, unique=True, null=True)
    macs = models.JSONField(default=list)
    name = models.TextField(blank=True)


class XenPower(models.Model):
    class Meta:
        managed = False
        verbose_name = "虚拟机开关机"
        default_permissions = ("change",)


class CloudHost(models.Model):
    """Local access permission for the read-only Huawei Cloud inventory."""

    class Meta:
        managed = False
        verbose_name = "云主机"
        default_permissions = ("view",)


class CloudHostPrice(models.Model):
    """Prices can include account-specific discounts."""

    class Meta:
        managed = False
        verbose_name = "云主机续费询价"
        default_permissions = ("view",)


# Retain existing budget records after retiring the standalone renewal page.
class CloudProduct(models.Model):
    class Platform(models.TextChoices):
        ALIYUN = "aliyun", "阿里云"
        HUAWEI = "huawei", "华为云"

    platform = models.CharField("云平台", max_length=12, choices=Platform)
    name = models.CharField("产品名称", max_length=80)

    class Meta:
        verbose_name = "云服务产品"
        ordering = ["platform", "name"]
        default_permissions = ()  # Managed together with CloudRenewal.
        constraints = [models.UniqueConstraint(fields=("platform", "name"), name="unique_cloud_platform_product")]

    def __str__(self):
        return f"{self.get_platform_display()} · {self.name}"


class CloudRenewal(models.Model):
    class Unit(models.TextChoices):
        YEAR = "year", "年"
        MONTH = "month", "月"

    year = models.PositiveSmallIntegerField("预算年度", db_index=True)
    product = models.ForeignKey(CloudProduct, on_delete=models.PROTECT, related_name="renewals", verbose_name="云产品")
    name = models.CharField("细项名称", max_length=150)
    original_amount = models.DecimalField("原金额", max_digits=12, decimal_places=2, blank=True, null=True)
    renewal_amount = models.DecimalField("续费金额", max_digits=12, decimal_places=2)
    expires_on = models.DateField("到期日期")
    term = models.PositiveSmallIntegerField("续费时长", default=1)
    unit = models.CharField("续费单位", max_length=5, choices=Unit, default=Unit.YEAR)
    custom_budget = models.BooleanField("手动规划", default=False)
    # One annual plan is written atomically. Store fixed-point decimal strings, not JSON floats.
    monthly = models.JSONField("月度预算")
    allocations = models.JSONField("部门分摊", default=list, blank=True)
    note = models.CharField("备注", max_length=255, blank=True)

    class Meta:
        verbose_name = "云服务续费"
        ordering = ["expires_on", "pk"]

    def __str__(self):
        return f"{self.year} · {self.name}"


class PhysicalHost(models.Model):
    XEN_PURPOSE = "实体机虚拟化开通虚拟机使用"
    CAPACITY_FIELDS = ("memory", "memory_used", "memory_remaining", "disk", "disk_used", "disk_remaining")

    @property
    def can_list_guests(self):
        return self.purpose == self.XEN_PURPOSE and not self.collection_disabled

    @staticmethod
    def _usage(percent):
        level = "critical" if percent >= 90 else "warning" if percent >= 70 else "normal"
        return {"percent": percent, "level": level}

    @property
    def memory_usage(self):
        try:
            total, used = map(float, (self.memory, self.memory_used))
        except (TypeError, ValueError):
            return None
        if not (isfinite(total) and total > 0 and 0 <= used <= total):
            return None
        return self._usage(round(used / total * 100))

    @property
    def disk_usage(self):
        try:
            total, used, available = map(float, (self.disk, self.disk_used, self.disk_remaining))
        except (TypeError, ValueError):
            return None
        if not (0 <= used <= total and 0 <= available <= total and used + available > 0):
            return None
        if not all(map(isfinite, (total, 100 * used, used + available))):
            return None
        # Like df Use%, exclude reserved blocks from the denominator and round up.
        return self._usage(ceil(100 * used / (used + available)))

    @property
    def collection_disabled(self):
        return "停用" in (self.purpose or "")

    @property
    def collection_type(self):
        purpose = self.purpose or ""
        if "集群" in purpose:
            return "ubuntu"
        if self.can_list_guests:
            return "xen"
        return "unsupported"

    id = models.AutoField(primary_key=True, verbose_name="ID")
    server_ip = models.CharField(max_length=50, blank=True, null=True, db_column="服务器IP", verbose_name="服务器IP")
    model_name = models.CharField(max_length=50, blank=True, null=True, db_column="型号", verbose_name="型号")
    purchase_channel = models.CharField(max_length=50, blank=True, null=True, db_column="购买途径", verbose_name="购买途径")
    purchase_date = models.CharField(max_length=50, blank=True, null=True, db_column="购买日期", verbose_name="购买日期")
    port = models.CharField(max_length=50, blank=True, null=True, db_column="端口", verbose_name="端口")
    login_password = models.CharField(max_length=50, blank=True, null=True, db_column="登录密码", verbose_name="登录密码")
    memory = models.CharField(max_length=50, blank=True, null=True, db_column="内存", verbose_name="内存")
    disk = models.CharField(max_length=50, blank=True, null=True, db_column="磁盘", verbose_name="磁盘")
    disk_type = models.CharField(max_length=50, blank=True, null=True, db_column="硬盘类型", verbose_name="硬盘类型")
    memory_used = models.CharField(max_length=50, blank=True, null=True, db_column="内存已使用", verbose_name="内存已使用")
    disk_used = models.CharField(max_length=50, blank=True, null=True, db_column="磁盘已使用", verbose_name="磁盘已使用")
    memory_remaining = models.CharField(max_length=50, blank=True, null=True, db_column="内存剩余", verbose_name="内存剩余")
    disk_remaining = models.CharField(max_length=50, blank=True, null=True, db_column="磁盘剩余", verbose_name="磁盘剩余")
    remaining_capacity = models.CharField(max_length=50, blank=True, null=True, db_column="剩余可开", verbose_name="剩余可开")
    department = models.CharField(max_length=50, blank=True, null=True, db_column="部门", verbose_name="部门")
    purpose = models.CharField(max_length=50, blank=True, null=True, db_column="用途", verbose_name="用途")

    class Meta:
        db_table = "xenserver"
        ordering = ["-id"]
        verbose_name = "物理机"
        verbose_name_plural = "物理机"

    def __str__(self):
        return self.server_ip or f"物理机-{self.pk}"

    @property
    def login_password_plaintext(self):
        return get_instance_secret(self, "login_password")


class Namespace(models.Model):
    id = models.AutoField(primary_key=True, verbose_name="ID")
    namespace_name = models.CharField(max_length=50, blank=True, null=True, db_column="命名空间", verbose_name="命名空间")
    space_owner = models.CharField(max_length=50, blank=True, null=True, db_column="空间归属", verbose_name="空间归属")
    request_department = models.CharField(max_length=50, blank=True, null=True, db_column="申请部门", verbose_name="申请部门")
    space_contact = models.CharField(max_length=50, blank=True, null=True, db_column="空间对接人", verbose_name="空间对接人")
    service_engineer = models.CharField(max_length=50, blank=True, null=True, db_column="服务工程师", verbose_name="服务工程师")
    open_date = models.DateField(blank=True, null=True, db_column="开通日期", verbose_name="开通日期")
    expiry_date = models.DateField(blank=True, null=True, db_column="到期日期", verbose_name="到期日期")
    purpose = models.CharField(max_length=50, blank=True, null=True, db_column="用途", verbose_name="用途")
    disabled = models.CharField(max_length=50, blank=True, null=True, db_column="是否停用", verbose_name="是否停用")

    class Meta:
        db_table = "bseip"
        ordering = ["-id"]
        verbose_name = "NameSpace"
        verbose_name_plural = "NameSpace"

    def __str__(self):
        return self.namespace_name or f"NameSpace-{self.pk}"

    @property
    def disabled_label(self):
        value = (self.disabled or "").strip().lower()
        if value in {"是", "y", "yes", "1", "true", "停用", "禁用", "disabled"}:
            return "停用"
        if value in {"否", "n", "no", "0", "false", "启用", "正常", "enabled"}:
            return "启用"
        return (self.disabled or "-").strip() or "-"


class QualificationManagement(models.Model):
    id = models.AutoField(primary_key=True, verbose_name="ID")
    qualification_category = models.CharField(max_length=100, blank=True, null=True, verbose_name="资质类别")
    belong_entity = models.CharField(max_length=100, blank=True, null=True, verbose_name="归属主体")
    belong_department = models.CharField(max_length=100, blank=True, null=True, verbose_name="归属部门")
    qualification_name = models.CharField(max_length=100, blank=True, null=True, verbose_name="资质名称")
    manager = models.CharField(max_length=100, blank=True, null=True, verbose_name="管理员")
    usage = models.CharField(max_length=100, blank=True, null=True, verbose_name="用途")
    cost = models.CharField(max_length=100, blank=True, null=True, verbose_name="费用")
    account = models.CharField(max_length=100, blank=True, null=True, verbose_name="账号")
    password = models.CharField(max_length=100, blank=True, null=True, verbose_name="密码（加密存储）")
    status = models.CharField(max_length=100, blank=True, null=True, verbose_name="状态")
    expire_date = models.DateField(blank=True, null=True, verbose_name="到期日")
    remark = models.CharField(max_length=200, blank=True, null=True, verbose_name="备注说明")
    supplier_name = models.CharField(max_length=100, blank=True, null=True, verbose_name="供应商")
    last_update_time = models.DateTimeField(blank=True, null=True, verbose_name="最新修改日期")
    create_time = models.DateTimeField(blank=True, null=True, verbose_name="创建时间")

    class Meta:
        managed = False
        db_table = "qualification_management"
        ordering = ["-id"]
        verbose_name = "资质管理"
        verbose_name_plural = "资质管理"

    def __str__(self):
        return self.qualification_name or f"资质-{self.pk}"

    @property
    def status_label(self):
        return (self.status or "-").strip() or "-"

    @property
    def password_plaintext(self):
        return get_instance_secret(self, "password")


class PurchaseDetail(models.Model):
    id = models.AutoField(primary_key=True, verbose_name="ID")
    parent = models.ForeignKey(
        QualificationManagement,
        on_delete=models.CASCADE,
        related_name="purchase_details",
        db_column="parent_id",
        db_constraint=False,
        verbose_name="资质",
    )
    create_time = models.DateTimeField(default=timezone.now, verbose_name="购买记录创建时间")
    cost_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0, verbose_name="成本金额")
    expire_date = models.DateTimeField(blank=True, null=True, verbose_name="到期日期")
    remark = models.CharField(max_length=200, blank=True, null=True, verbose_name="补充说明/备注")

    class Meta:
        managed = False
        db_table = "purchase_detail"
        ordering = ["-id"]
        verbose_name = "资质采购明细"
        verbose_name_plural = "资质采购明细"

    def __str__(self):
        return f"明细-{self.pk}"


class ServiceInventoryJob(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    kind = models.CharField(max_length=16, db_index=True)
    operator = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True)
    total_hosts = models.PositiveIntegerField()
    interrupted = models.BooleanField(default=False)

    class Meta:
        default_permissions = ("view", "change")
        verbose_name = "服务扫描"
        ordering = ["-created_at"]


class ServiceInventoryResult(models.Model):
    job = models.ForeignKey(ServiceInventoryJob, related_name="results", on_delete=models.CASCADE)
    asset_id = models.PositiveIntegerField()
    successful = models.BooleanField()
    payload = models.JSONField()
    counts = models.JSONField(default=dict)

    class Meta:
        default_permissions = ()
        verbose_name = "服务扫描结果"
        unique_together = (("job", "asset_id"),)
        ordering = ["asset_id"]


class InventoryHostKey(models.Model):
    endpoint = models.CharField(max_length=64, primary_key=True)
    fingerprint = models.CharField(max_length=64)
    key_algorithm = models.CharField(max_length=64, blank=True, default="")
    approved_by = models.CharField(max_length=150)
    approved_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        verbose_name = "服务扫描主机指纹"
