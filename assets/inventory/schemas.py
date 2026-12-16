from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from .service_state import RuntimeStatus, runtime_status


class AssetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    host_ip: str | None
    vm_ip: str | None
    operating_system: str | None
    system_version: str | None
    username: str | None
    ssh_port: int | None
    cpu: int | None
    memory_gb: int | None
    disk_gb: int | None
    applicant: str | None
    department: str | None
    purpose: str | None
    environment: str | None
    activated_on: date | None
    usage_status: str | None
    expires_on: date | None


class AssetPage(BaseModel):
    items: list[AssetRead]
    total: int
    limit: int
    offset: int


class PortInfo(BaseModel):
    protocol: str
    address: str
    port: int
    pid: int | None = None
    process: str | None = None


class PublishedPort(BaseModel):
    host_address: str
    host_port: int
    container_port: int
    protocol: str


class ServiceInfo(BaseModel):
    name: str
    description: str = ""
    state: str
    sub_state: str
    startup_state: str
    auto_start: bool | None
    main_pid: int | None
    ports: list[PortInfo] = Field(default_factory=list)
    source: Literal["service", "container"] = "service"
    process_names: list[str] = Field(default_factory=list)
    process_ids: list[int] = Field(default_factory=list)
    published_ports: list[PublishedPort] = Field(default_factory=list)

    @computed_field
    @property
    def runtime_status(self) -> RuntimeStatus:
        return runtime_status(self.state, self.sub_state)


class InventoryResponse(BaseModel):
    asset: AssetRead
    target_ip: str
    init_system: str
    collected_at: datetime
    services: list[ServiceInfo]
    unmatched_listeners: list[PortInfo]
    warnings: list[str]


class ConnectionTestResponse(BaseModel):
    connected: bool
    asset_id: int
    target_ip: str
    hostname: str
    operating_system: str


class ConnectionJobSummary(BaseModel):
    job_id: str
    status: Literal["queued", "running", "completed"] = "queued"
    total_hosts: int
    completed_hosts: int = 0
    successful_hosts: int = 0
    failed_hosts: int = 0
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class ConnectionResult(BaseModel):
    asset_id: int
    vm_ip: str
    ssh_port: int | None
    username: str | None
    operating_system: str
    system_version: str
    status: Literal["success", "failed"]
    hostname: str | None = None
    error: str | None = None
    elapsed_ms: int
    checked_at: datetime


class ConnectionResultPage(BaseModel):
    items: list[ConnectionResult]
    total: int
    limit: int
    offset: int


class BatchInventoryJobSummary(BaseModel):
    job_id: str
    status: Literal["queued", "running", "completed"]
    total_hosts: int
    completed_hosts: int
    successful_hosts: int
    failed_hosts: int
    row_count: int
    history_verified: int = 0
    risk_row_count: int = 0
    high_risk_count: int = 0
    medium_risk_count: int = 0
    low_risk_count: int = 0
    unknown_risk_count: int = 0
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    retrying_hosts: list[int] = Field(default_factory=list)


class InventoryRetryResponse(BaseModel):
    asset_id: int
    successful: bool
    job: BatchInventoryJobSummary


class BatchInventoryRow(BaseModel):
    asset_id: int
    vm_ip: str
    operating_system: str
    system_version: str
    service_name: str | None = None
    description: str = ""
    state: str | None = None
    sub_state: str | None = None
    startup_state: str | None = None
    auto_start: bool | None = None
    main_pid: int | None = None
    ports: list[PortInfo] = Field(default_factory=list)
    row_type: Literal["service", "listener", "container", "host"]
    process_names: list[str] = Field(default_factory=list)
    process_ids: list[int] = Field(default_factory=list)
    published_ports: list[PublishedPort] = Field(default_factory=list)
    scan_status: Literal["success", "failed"]
    error: str | None = None
    retrying: bool = False
    risk_level: Literal["high", "medium", "low", "none", "unknown"] = "unknown"
    risk_reason: str = "尚未进行风险判定"

    @computed_field
    @property
    def runtime_status(self) -> RuntimeStatus:
        return runtime_status(self.state, self.sub_state)


class BatchInventoryRowPage(BaseModel):
    items: list[BatchInventoryRow]
    total: int
    limit: int
    offset: int
