from contextlib import closing

import pymysql
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from bsecp import mysql_auth, sqlserver_auth
from config.db_tls import require_tls, mysql_tls_options
from monitoring.services import _k8s_db_config


def check_main():
    with connection.cursor() as cursor:
        cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
        return bool(cursor.fetchone()[1])


def check_mysql(open_connection):
    with closing(open_connection()) as db, db.cursor() as cursor:
        cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
        row = cursor.fetchone()
        return bool(row["Value"] if isinstance(row, dict) else row[1])


def check_sqlserver():
    with closing(sqlserver_auth._connect()) as db, db.cursor() as cursor:
        cursor.execute("SELECT encrypt_option FROM sys.dm_exec_connections WHERE session_id = @@SPID")
        return str(cursor.fetchone()[0]).upper() == "TRUE"


class Command(BaseCommand):
    help = "检查生产数据库会话加密，不打印地址、账号或连接字符串"

    def handle(self, **options):
        if not require_tls():
            raise CommandError("当前未强制 TLS。此命令仅用于 DB_REQUIRE_TLS=true 时的加密检查，直连无需执行。")
        checks = {}
        if connection.vendor == "mysql":
            checks["MYSQL"] = check_main
        if settings.MYSQL_AUTH.get("HOST"):
            checks["MYSQL_AUTH"] = lambda: check_mysql(mysql_auth._connect)
        if settings.MONITORING_K8S_DB.get("NAME"):
            checks["MONITORING_K8S_DB"] = lambda: check_mysql(
                lambda: pymysql.connect(**_k8s_db_config(), **mysql_tls_options("MONITORING_K8S_DB"))
            )
        if settings.SQLSERVER_AUTH.get("HOST"):
            checks["SQLSERVER_AUTH"] = check_sqlserver
        if not checks:
            raise CommandError("未配置网络数据库。")
        failed = False
        for label, check in checks.items():
            try:
                if check():
                    self.stdout.write(f"{label}  已确认会话加密")
                    continue
                reason = "未加密"
            except Exception as exc:
                reason = "无法确认，请检查驱动、证书、连接及查询权限"
                cause = exc.__cause__ or exc
                if isinstance(cause, pymysql.OperationalError) and cause.args[:1] == (2026,):
                    reason = "服务端未声明支持 TLS，已拒绝登录"
                elif label == "SQLSERVER_AUTH" and exc.args[:1] in (("IM002",), ("IM003",)):
                    reason = "请安装 Microsoft ODBC Driver 18 for SQL Server"
            failed = True
            self.stderr.write(f"{label}  {reason}")
        if failed:
            raise CommandError("部分数据库未通过加密检查。")
