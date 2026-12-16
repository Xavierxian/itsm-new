from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .schemas import BatchInventoryRow

RiskLevel = Literal["high", "medium", "low", "none", "unknown"]


@dataclass(frozen=True)
class DefaultPortRule:
    name: str
    aliases: tuple[str, ...]
    ports: tuple[int, ...]
    exposed_level: Literal["high", "medium", "low"]
    recommendation: str


@dataclass(frozen=True)
class RiskAssessment:
    level: RiskLevel
    reason: str


DEFAULT_PORT_RULES = (
    DefaultPortRule(
        "MySQL / MariaDB",
        ("mysql", "mysqld", "mariadb"),
        (3306,),
        "high",
        "修改默认端口，并通过防火墙仅允许应用服务器访问",
    ),
    DefaultPortRule(
        "PostgreSQL",
        ("postgresql", "postgres"),
        (5432,),
        "high",
        "修改默认端口，并限制数据库访问来源",
    ),
    DefaultPortRule(
        "Redis",
        ("redis-server", "redis"),
        (6379,),
        "high",
        "修改默认端口，启用认证，并禁止直接对外暴露",
    ),
    DefaultPortRule(
        "MongoDB",
        ("mongod", "mongodb"),
        (27017,),
        "high",
        "修改默认端口，启用认证，并限制访问网段",
    ),
    DefaultPortRule(
        "Elasticsearch",
        ("elasticsearch",),
        (9200, 9300),
        "high",
        "限制集群端口访问并启用身份认证与 TLS",
    ),
    DefaultPortRule(
        "Memcached",
        ("memcached",),
        (11211,),
        "high",
        "禁止对外暴露，并限制为可信应用网段访问",
    ),
    DefaultPortRule(
        "Oracle Database",
        ("oracle", "tnslsnr"),
        (1521,),
        "high",
        "修改监听端口并限制数据库访问来源",
    ),
    DefaultPortRule(
        "Microsoft SQL Server",
        ("mssql", "sqlservr"),
        (1433,),
        "high",
        "修改默认端口并限制数据库访问来源",
    ),
    DefaultPortRule(
        "Docker Remote API",
        ("dockerd", "docker"),
        (2375, 2376),
        "high",
        "关闭非必要远程 API；必须启用时使用 TLS 和访问控制",
    ),
    DefaultPortRule(
        "ZooKeeper",
        ("zookeeper",),
        (2181,),
        "high",
        "限制客户端端口访问并启用认证",
    ),
    DefaultPortRule(
        "SSH",
        ("sshd", "ssh.service", "openssh"),
        (22,),
        "medium",
        "修改默认端口，并优先使用密钥认证与来源限制",
    ),
    DefaultPortRule(
        "FTP",
        ("vsftpd", "proftpd", "pure-ftpd", "ftp.service"),
        (21,),
        "medium",
        "停用明文 FTP，改用 SFTP；无法停用时限制访问来源",
    ),
    DefaultPortRule(
        "Telnet",
        ("telnet",),
        (23,),
        "high",
        "立即停用明文 Telnet 并改用 SSH",
    ),
    DefaultPortRule(
        "RabbitMQ",
        ("rabbitmq", "beam.smp"),
        (5672, 15672),
        "medium",
        "修改默认端口并限制管理端口访问来源",
    ),
    DefaultPortRule(
        "Consul",
        ("consul",),
        (8300, 8301, 8302, 8500, 8501, 8502, 8600),
        "medium",
        "限制集群和管理端口访问，并启用 ACL 与 TLS",
    ),
    DefaultPortRule(
        "Prometheus",
        ("prometheus",),
        (9090,),
        "medium",
        "限制监控端口访问来源，并在入口增加认证",
    ),
    DefaultPortRule(
        "Prometheus Node Exporter",
        ("node_exporter", "node-exporter"),
        (9100,),
        "medium",
        "仅允许监控服务器访问采集端口",
    ),
    DefaultPortRule(
        "Prometheus Pushgateway",
        ("pushgateway",),
        (9091,),
        "medium",
        "限制采集端口访问来源并增加认证",
    ),
    DefaultPortRule(
        "Grafana",
        ("grafana",),
        (3000,),
        "medium",
        "修改默认端口，并通过反向代理启用 TLS 和认证",
    ),
    DefaultPortRule(
        "Jenkins",
        ("jenkins",),
        (8080,),
        "medium",
        "避免直接暴露管理端口，并限制访问来源",
    ),
    DefaultPortRule(
        "Tomcat",
        ("tomcat", "catalina"),
        (8080,),
        "medium",
        "避免直接暴露默认端口，并关闭非必要管理应用",
    ),
    DefaultPortRule(
        "Nginx",
        ("nginx",),
        (80, 443),
        "low",
        "标准 Web 端口应配合 TLS、补丁管理和访问控制，改端口不能替代安全加固",
    ),
    DefaultPortRule(
        "Apache HTTP",
        ("httpd", "apache2"),
        (80, 443),
        "low",
        "标准 Web 端口应配合 TLS、补丁管理和访问控制，改端口不能替代安全加固",
    ),
)


def _is_loopback(address: str) -> bool:
    normalized = address.strip().lower().strip("[]")
    return normalized == "localhost" or normalized == "::1" or normalized.startswith("127.")


def _find_rule(row: BatchInventoryRow) -> DefaultPortRule | None:
    process_names = " ".join(port.process or "" for port in row.ports)
    searchable = f"{row.service_name or ''} {row.description} {process_names}".lower()
    return next(
        (rule for rule in DEFAULT_PORT_RULES if any(alias in searchable for alias in rule.aliases)),
        None,
    )


def _local_level(level: Literal["high", "medium", "low"]) -> Literal["medium", "low"]:
    return "medium" if level == "high" else "low"


def assess_inventory_row(row: BatchInventoryRow) -> BatchInventoryRow:
    if row.scan_status == "failed":
        return row.model_copy(
            update={
                "risk_level": "unknown",
                "risk_reason": "主机扫描失败，无法进行端口风险判定",
            }
        )
    if not row.ports:
        return row.model_copy(
            update={
                "risk_level": "unknown",
                "risk_reason": "未发现监听端口，无法判定默认端口风险",
            }
        )

    rule = _find_rule(row)
    if rule is None:
        return row.model_copy(
            update={
                "risk_level": "unknown",
                "risk_reason": "服务未命中内置默认端口规则，需要人工复核",
            }
        )

    matched = [port for port in row.ports if port.port in rule.ports]
    if not matched:
        defaults = "、".join(str(port) for port in rule.ports)
        return row.model_copy(
            update={
                "risk_level": "none",
                "risk_reason": f"{rule.name} 未使用已知默认端口（{defaults}）",
            }
        )

    externally_listening = any(not _is_loopback(port.address) for port in matched)
    level: RiskLevel = (
        rule.exposed_level if externally_listening else _local_level(rule.exposed_level)
    )
    endpoints = "、".join(f"{port.address}:{port.port}/{port.protocol}" for port in matched)
    if row.row_type == "container":
        exposure = "容器网络内监听，不代表宿主机端口暴露；请结合宿主机映射和网络模式复核"
    else:
        exposure = "对外监听" if externally_listening else "仅本机监听"
    return row.model_copy(
        update={
            "risk_level": level,
            "risk_reason": (
                f"{rule.name} 使用默认端口 {endpoints}（{exposure}）。{rule.recommendation}"
            ),
        }
    )
