# ITSM Platform

企业内部 ITSM 平台（Django 5 + MySQL + Redis + Celery）。

## 快速启动
1. 创建并激活虚拟环境。
2. 安装依赖：`python -m pip install --upgrade pip==26.3.1 && python -m pip install -r requirements.txt`
3. 复制环境变量模板：`.env.example` -> `.env`
4. 在 .env 中配置连接参数，默认允许数据库直连。按 [部署文档](docs/PRODUCTION_DEPLOYMENT.md) 配置签名密钥、字段加密密钥、数据库、可选 TLS 与 Redis。
5. 执行迁移：`python manage.py migrate`
6. 创建管理员：`python manage.py createsuperuser`
7. 启动服务：`python manage.py runserver`

## 生产运行（Windows/Linux 通用）
- 统一入口：`python scripts/production_runner.py`
- 该入口会按配置自动执行 `migrate`、`collectstatic`，并拉起：
  - Django Web（Linux 优先 Gunicorn，Windows 使用 Waitress）
  - Celery Worker
  - Celery Beat
  - 物理机和虚拟机采集进程 `xen_scheduler`
- 默认启用 WhiteNoise 静态文件服务（无 Nginx 也可运行）。
- 该入口会强制使用 `DJANGO_ENV=production` 与 `DJANGO_DEBUG=False`。

### Linux 常驻（systemd）
1. 根据实际路径修改 `deploy/systemd/itsm-all.service`。
2. 安装服务：
   - `sudo cp deploy/systemd/itsm-all.service /etc/systemd/system/itsm-all.service`
   - `sudo systemctl daemon-reload`
   - `sudo systemctl enable --now itsm-all`
3. 查看日志：`journalctl -u itsm-all -f`

### Windows 常驻（任务计划）
1. 管理员 PowerShell 执行：`./deploy/windows/install-startup-task.ps1`
2. 启动脚本：`deploy/windows/start-itsm-prod.ps1`
3. 卸载任务：`./deploy/windows/uninstall-startup-task.ps1`

## 调度器自动启动
- 开发环境下执行 `python manage.py runserver` 时，项目会自动启动 Celery `worker+beat`（用于执行定时任务）。
- 默认开关：`AUTO_START_CELERY_ON_RUNSERVER=True`。
- 如需关闭自动启动：设置 `AUTO_START_CELERY_ON_RUNSERVER=False`。
- 该自动启动机制依赖 Redis（`REDIS_URL` 或 `REDIS_HOST` 已配置）。

## ARP 表缓存
在 `.env` 中配置 `ARP_HOST`、`ARP_PORT`、`ARP_USERNAME`、`ARP_PASSWORD` 和 Redis。使用只读设备账号，Telnet 仅适用于可信内网。
生产环境由 Celery Beat 和 Worker 每 10 分钟采集一次。未启用 Celery 时，可在虚拟环境中单独运行 `python manage.py arp_scheduler`，启动后立即尝试采集。两种方式任选一种。
页面读取 Redis 中最近一次成功的记录。手动刷新成功后，下一次自动采集从成功时起重新计时 3 小时。手动刷新失败时保留原记录和采集计划。重新打开页面不会重置倒计时。

## 上网管理（深信服 AC）

在深信服 AC 上启用开放接口，将 ITSM 服务器的出口 IP 加入白名单。将设备地址和共享密钥分别填入本机 `.env` 的 `SANGFOR_AC_URL` 和 `SANGFOR_AC_SECRET`。地址包含协议和端口，例如 `http://192.0.2.10:9999`。优先使用 HTTPS，内网 HTTP 受平台 `ALLOW_INSECURE_UPSTREAM_HTTP` 配置限制。

部署时执行 `python manage.py migrate`，生产环境还需执行 `python manage.py collectstatic --noinput` 并重启 Web 服务。管理员可在角色或用户权限中授予“网络管理 → 上网管理”的查看权限。此功能无需额外启动调度器。

访问 `/network/internet/` 查看设备概览、用户和应用流量排行、用户与组及上网策略。仅调用查询接口，不接入 BindInfo。概览与排行按查询条件缓存 30 秒，手动刷新会复用 5 秒内的结果。

AC 12.0.14 的开放接口提供在线人数，明细可通过下面的只读控制台采集器同步。此版本不请求流控策略。未配置控制台采集器且设备支持扩展接口时，在线用户使用设备 API，单次最多返回 100 条。

### 在线用户明细（可选）

1. 使用仅有“在线用户管理”查看权限的专用账号。将 `SANGFOR_AC_WEB_URL`、`SANGFOR_AC_WEB_USERNAME`、`SANGFOR_AC_WEB_PASSWORD` 写入本机 `.env`。后台地址使用 HTTPS，与开放接口主机名相同，例如 `https://192.0.2.10/index.php`。如使用内网证书，请通过可信渠道核对服务器证书的 SHA-256 指纹，填入 `SANGFOR_AC_WEB_CERT_SHA256`。证书变更后须重新核对。
2. 采集器与 Web 使用同一个 Redis。安装项目依赖后，在采集器运行账号下执行 `python -m playwright install chromium`。Linux 首次安装需准备 Chromium 运行库，Windows 未安装 Playwright Chromium 时可用本机 Google Chrome。
3. 运行 `python manage.py ac_online_scheduler --once` 验证一次，然后单独常驻运行 `python manage.py ac_online_scheduler`。Linux 可参考 `deploy/systemd/itsm-ac-online.service`，按实际安装路径和运行账号调整。该独立服务无需启动 Celery，修改配置后重启它和 Web 服务。

网页采集器复用独立的只读会话，每次同步完成后等待 5 分钟。点击设备概览的在线用户数可打开列表，已打开的列表每 5 分钟读取一次最新缓存，保留已提交的筛选和分页。正在编辑筛选条件时暂停自动刷新。点击刷新可请求提前同步。仅抓取表格展示的用户字段，不执行冻结、注销等操作。只有分页范围、记录数和去重校验通过后才会替换 Redis 中的列表。上次成功的记录最多保留 10 分钟，过期后停止展示。登录未能打开在线用户菜单时会停止采集，以免反复尝试导致账号锁定。请检查只读权限、验证码要求及凭据后再重启。设备升级导致页面结构改变时需要重新验证。

## 云主机（华为云 ECS）

「资产管理 → 云主机」通过华为云 [ListCloudServers](https://support.huaweicloud.com/api-ecs/ecs_02_0107.html) 查询单个区域和项目下可见的 ECS，排除回收站。只提供查看权限，不执行电源、续费、登录或删除操作。

1. 在服务器的 `.env` 设置 `HUAWEICLOUD_REGION`（默认华东-上海一 `cn-east-3`）和该区域的 `HUAWEICLOUD_SDK_PROJECT_ID`。可在「我的凭证 → API 凭证」[查看项目 ID](https://support.huaweicloud.com/api-ecs/ecs_01_0016.html)。
2. 填写专用 IAM 用户的 `HUAWEICLOUD_SDK_AK` 和 `HUAWEICLOUD_SDK_SK`，授予目标范围内的 ECS 列表查询权限。临时凭据还需配套的 `HUAWEICLOUD_SDK_SECURITY_TOKEN`。如果账号只被授权特定企业项目，设置 `HUAWEICLOUD_ENTERPRISE_PROJECT_ID`。保管好凭据，勿将其提交到代码库。
3. 安装 `requirements.txt`，执行 `python manage.py migrate`，生产环境执行 `python manage.py collectstatic --noinput`，重启 Web 服务。通过角色或用户权限单独授予「云主机」查看权限。获授权用户可以查看上述凭据范围内的全部实例信息。

列表按需查询，完整结果缓存 60 秒。「刷新列表」会重新请求，5 秒内重复点击复用最近结果。临时网络故障时会标注并显示最近 10 分钟内的完整结果，鉴权失败时清除缓存。页面不定时轮询，不将实例写入物理机或虚拟机表。到期提醒包含已到期和未来 30 天内到期的实例，按上海时间计算，仅统计接口返回了到期时间的记录。

### 续费询价

同时具备「云主机」和「云主机续费询价」查看权限的用户，可以在包年/包月实例的计费列查询价格。默认查询 1 年，可切换 1 至 11 个月或 1 至 5 年，以具体实例支持的时长为准。询价前会核对当前项目的实例列表，无法核对时停止询价。

询价使用同一套华为云凭据。总价以[查询包年/包月资源的续订金额](https://support.huaweicloud.com/api-oce/bcloud_01007.html)为准，包含当前实例及其从资源，不额外包含关联资源。页面不保存报价，不提供续费下单、支付或自动续费功能，无需授予下单或支付权限。

费用组成通过[查询包年/包月资源列表](https://support.huaweicloud.com/api-oce/api_order_00021.html)获取所属计费项，再按同一时长[查询包年/包月产品价格](https://support.huaweicloud.com/api-oce/bcloud_01002.html)。需要华为云只读权限 `billing:subscription:view` 以及查看折扣的 `billing:contract:viewDiscount`。仅当分项与续费报价的币种、适用折扣、官网价及优惠后合计均核对一致时显示明细。可展开「配置费用」查看主机和各云硬盘的价格。优惠金额按所选时长的官网价与报价之差计算。

「批量续费询价」沿用上述查看权限。可多选或全选当前筛选结果中所有分页的包年/包月实例，默认询价 1 年。批量模式默认包含关联资源，例如单独计费的弹性公网 IP，可取消勾选以仅统计云主机。每次最多向华为云提交 10 台主机询价，按资源 ID 去重后汇总，部分资源报价缺失或失败时不展示总价。

## 物理机和虚拟机采集
生产统一入口默认启动 `xen_scheduler`。已有独立采集服务的部署可以给统一入口加 `--skip-xen-scheduler`。开发环境在 Web 服务之外运行 `python manage.py xen_scheduler`，两者使用相同的数据库和 Redis。

每台主机独立计时，采集成功后 3 小时再执行。Xen 宿主机在同一次 SSH 连接中先采集内存及 `/dev/mapper/XSLocalEXT` 的磁盘用量并写入 `xenserver`，再读取虚拟机列表、同步资产和更新 Redis。Ubuntu 集群只采集物理机资源。用途包含“停用”的主机跳过采集。

手动刷新物理机资源会提前执行同一流程。单独刷新虚拟机列表保留物理机采集计划。采集失败后通常在 60 秒后重试，主机正在查询时等待 180 秒。

## 安全基线
- 生产环境必须设置：`DJANGO_ENV=production`。
- 生产必须显式提供：`DJANGO_ALLOWED_HOSTS`、`DJANGO_CSRF_TRUSTED_ORIGINS`。
- 建议开启：`DJANGO_SECURE_SSL_REDIRECT=True`、`DJANGO_SESSION_COOKIE_SECURE=True`、`DJANGO_CSRF_COOKIE_SECURE=True`。
- 建议配置：`FIELD_ENCRYPTION_KEY`（Fernet key）用于敏感字段加密。
- 建议开启：`SERVE_STATIC_WITH_DJANGO=True`（无 Nginx 时）。
- 默认启用登录失败计数、账号锁定与基于 Redis 的登录限流。

## 注意
- 项目支持 Redis 缓存与 Celery broker/backend。
