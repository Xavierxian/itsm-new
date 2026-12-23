# Production Deployment Guide

This project can run in production on both Linux and Windows without Nginx.

## 1. Prerequisites
- Python virtual environment ready (`.venv`)
- Redis available and reachable
- Database configured in `.env`
- `DJANGO_ENV=production`
- `DJANGO_DEBUG=False`

## Ubuntu 数据库连接

默认允许直连，保留原有 .env 即可。MySQL 使用 PyMySQL，SQL Server 使用 pymssql，无需系统 ODBC 驱动。直连可能以明文传输查询和结果，包括虚拟机密码。仅在受控网络使用。可用 `python manage.py check --database default` 检查主库。直连部署无需执行 check_db_tls。

### 可选强制 TLS

设置 `DB_REQUIRE_TLS=true` 后所有数据库强制使用 TLS。即使没有开启全局开关，非空的 SSL_CA 配置也会让对应 MySQL 连接强制校验证书。

上线前先为主库、授权 MySQL 和监控 MySQL 启用 TLS。数据库证书的 SAN 需要包含对应 HOST 的 DNS 名称，使用 IP 连接时需包含对应 IP。SQL Server 也需要配置可信的服务端证书。仅修改应用无法让不支持 TLS 的数据库接受加密连接。

连接账号、密码、地址、端口和库名仍由 `.env` 提供。限制文件仅服务账号可读，例如设置属主为服务账号并执行 `chmod 600 .env`。不要提交或公开该文件。生产环境使用 `DJANGO_ENV=production`。MySQL 默认读取系统 CA，私有 CA 可按下面示例配置。监控库未指定 CA 时沿用主库 CA。

```dotenv
MYSQL_SSL_CA=/etc/itsm/mysql-ca.pem
MYSQL_AUTH_SSL_CA=/etc/itsm/auth-ca.pem
MONITORING_K8S_DB_SSL_CA=/etc/itsm/mysql-ca.pem
```

使用授权 SQL Server 时，在 Ubuntu 上按发行版安装 Microsoft ODBC Driver 18 for SQL Server（msodbcsql18）和 unixODBC。将私有根 CA 的 PEM 文件以 .crt 后缀安装到 /usr/local/share/ca-certificates/ 并执行 `sudo update-ca-certificates`。生产连接使用 Encrypt=yes 和 TrustServerCertificate=no。安装 Python 包 pyodbc 后仍需系统驱动。

安装依赖后，在迁移、切流或重启 Web 和 Celery 前，以服务账号执行 `DJANGO_ENV=production python manage.py check_db_tls`。该命令检查已配置的会话，未能确认加密时返回非零。SQL Server 检查需要读取当前会话的 sys.dm_exec_connections，权限不足时请 DBA 代为核对。不要为检查授予应用额外的全局管理权限。

强制 TLS 时握手失败将停止连接。数据库中的虚拟机密码格式没有变化，仍须限制查询权限和备份访问。

## 2. Install dependencies
```bash
python -m pip install --upgrade pip==26.3.1 && python -m pip install -r requirements.txt
```

## 3. Configure environment
Use `.env.example` as baseline and ensure these are set:
- DJANGO_SECRET_KEY — generate a unique signing secret using Python secrets.token_urlsafe(64). Production rejects values that trigger Django W009.
- FIELD_ENCRYPTION_KEY — for fresh installations use a separate Fernet.generate_key() value. For existing deployments using the signing-key fallback, preserve the existing derived Fernet key before rotating the signing secret. Verify all encrypted records before and after. Keep both secrets in protected configuration outside version control. Rotating the signing key without fallbacks invalidates existing signed sessions and links.
- `DJANGO_ALLOWED_HOSTS`
- `DJANGO_CSRF_TRUSTED_ORIGINS`
- `SERVE_STATIC_WITH_DJANGO=True`
- `REDIS_URL` (or split Redis variables)

Optional production knobs:
- `PRODUCTION_WEB_SERVER=auto`
- `PRODUCTION_WEB_BIND_HOST=0.0.0.0`
- `PRODUCTION_WEB_BIND_PORT=8000`
- `PRODUCTION_WEB_WORKERS=4`
- `PRODUCTION_WEB_THREADS=2`
- `PRODUCTION_WAITRESS_THREADS=8`
- `PRODUCTION_CELERY_WORKER_CONCURRENCY=4`
- `PRODUCTION_CELERY_LOGLEVEL=INFO`

## 4. Start production stack
```bash
python scripts/production_runner.py
```

This command launches:
- Web server (`gunicorn` on Linux, `waitress` on Windows)
- `celery worker`
- `celery beat`
- `python manage.py xen_scheduler` for host and VM inventory every three hours

When a separate service already runs `xen_scheduler`, pass `--skip-xen-scheduler` to the runner. Use the same Redis and database settings for inventory and web processes.

The runner forces `DJANGO_ENV=production` and `DJANGO_DEBUG=False`.

If one process exits, the runner stops the others to avoid split-brain state.

## 5. Linux service mode
1. Update file paths in `deploy/systemd/itsm-all.service`.
2. Install service:
```bash
sudo cp deploy/systemd/itsm-all.service /etc/systemd/system/itsm-all.service
sudo systemctl daemon-reload
sudo systemctl enable --now itsm-all
```
3. Check logs:
```bash
journalctl -u itsm-all -f
```

## 6. Windows service mode
Run as Administrator in PowerShell:
```powershell
.\deploy\windows\install-startup-task.ps1
```

The task runs `deploy/windows/start-itsm-prod.ps1` at startup under `SYSTEM`.

Remove startup task:
```powershell
.\deploy\windows\uninstall-startup-task.ps1
```

## 7. Notes
- In production, do not use `python manage.py runserver`.
- Keep only one `celery beat` instance to avoid duplicate schedules.
- WhiteNoise serves static files directly from Django for no-Nginx deployments.
