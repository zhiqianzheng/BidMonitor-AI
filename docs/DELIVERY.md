# BidMonitor 企业独立部署版 2.1

交付范围是一个企业或团队的独立实例。多人共享本实例的公告、成员和线索数据；登录账号具有管理员、成员、只读三种角色。不同企业应分别部署和使用独立数据目录。本版本未实现多租户、订阅计费或支付功能。本交付为 Linux 服务源码包，Windows 和手机可用浏览器访问；此前下载的 Windows 2.0 免安装包不会自动获得本轮服务端升级。

## 访问和日常使用

通过交付的 HTTPS 地址登录。管理员使用本机私有文件或安装时指定的初始密码，首次登录后在右上角“账号”中修改。初始密码不随发布包分发，不存在通用默认密码。管理员在“数据与成员”中创建同事的账号，并通过可信渠道交付初始密码。

- 管理员：管理账号、成员、采集来源、采集模式，查看健康状态和操作审计，正常处理线索。
- 成员：搜索和导出公告，录入项目，加入线索并记录跟进；不能改采集计划或管理账号。
- 只读：查看公告与团队业务数据、导出；不能写入或控制采集。只读账号也应只发给有权查看本企业数据的人员。

账号停用、角色变更、密码重置立即撤销该账号的全部会话。主动退出会撤销当前会话。会话有效期 12 小时，Cookie 使用 Secure、HttpOnly 和 SameSite=Strict；写入接口校验会话对应的 CSRF token。密码使用带独立随机盐的 scrypt（N=131072,r=8,p=1），不保存明文。登录失败达到阈值后暂时限制尝试。密码、会话 token、联系人内容和请求正文不进入访问审计。

## 数据和连续采集

公告收录标题、原始 URL、发布时间和来源分类，搜索中排除结果类公告与已列入域名排除规则的第三方聚合站。记录数量不代表全国覆盖率。最终内容、有效性和发布日期应以原始发布页面为准。

连续模式会在本轮完成后接续下一轮；来源限流和失败冷却继续生效。自动更新跳过标记为“待适配”的来源，管理员可单独重试。异常来源不会计为成功，来源总量、成功状态、窗口为空、访问受限和需适配分别展示。实际交易平台不因使用商业域名而自动排除。

来源请求仅连接公网地址，连接时解析并校验 DNS 地址，使用同一次解析得到的 IP 建立 socket，保留 HTTPS 主机名验证。自动重定向逐跳校验；不继承本机代理环境变量。每个主机请求间隔至少 1 秒，来源自身的更长间隔仍保留。本版本的锁定依赖不包含浏览器驱动；需要浏览器或专用接口的站点需要另行适配和隔离验证。

管理员的“数据与成员”页面可查看最近采集记录、健康状态和操作审计。连续采集依赖后台服务和网络，关机或断网期间无法采集。登录网页不控制后台进程的生命周期。

## Linux 服务器安装

建议使用专用 Linux 服务器、Python 3.12、至少 4 核 CPU / 8 GB 内存及足够存放数据库和 7 份快照的磁盘。实际容量应以交付性能报告和增长量调整。部署单个采集进程；不要使用多 worker 同时启动同一数据库的采集器。SQLite WAL 适用于本版本的单实例团队部署，扩展到多实例前需要更换共享存储和任务协调架构。

1. 解压发布包，使用同目录 `.sha256` 校验文件；发布包内 `RELEASE-MANIFEST.json` 包含每个文件的校验值。
2. 安装系统 Python 3.12 和 venv 支持。由目标服务器管理员执行：

   ```bash
   python3 deploy/install_native.py --public-origin https://bids.example.com
   ```

   安装器使用独立的 `bidmonitor` 系统账号；代码位于 `/opt/bidmonitor/releases/2.1.0`，配置位于 `/etc/bidmonitor/workbench.env`，数据位于 `/var/lib/bidmonitor`。密码通过终端隐藏输入。自动化安装可以传入仅管理员可读的 `--admin-password-file`，禁止将密码直接放在命令行。
3. 安装器按锁定版本和包哈希安装依赖，备份已有数据、执行添加式数据库迁移，并安装主服务、网关、备份和监控定时器。同版本目录不会被覆盖。
4. 将域名解析到服务器，配置 HTTPS 入口。`deploy/Caddyfile` 提供 Caddy 示例，将 HTTPS 请求转发至 `127.0.0.1:18768`。配置中的域名必须与 `BIDMONITOR_PUBLIC_ORIGIN` 完全一致。不要把 8765 或 18768 端口直接开放到公网。TLS 入口由部署方配置，不会擅自覆盖已有的反向代理或其他网站。
5. 执行下文验收，再邀请真实用户登录。正式服务应使用专用服务器；本机 Tailscale 体验地址不提供生产可用性承诺。

密码和会话库为独立的 `security.db`。业务数据库和账号库均在私有数据目录，不纳入源码包。服务具有只读系统/代码目录、受限可写数据目录、独立临时目录和资源限制。

## 备份与恢复

每天生成业务库和账号库的 SQLite 一致性快照，进行 `quick_check` 和 SHA-256 校验，成功后才发布快照目录。默认保留最近 7 个完整快照。失败产生的临时目录不会被当成成功备份。定时器只轮转该工具创建的 `snapshot-*` 目录，不删除原有手工备份。

```bash
python -m apps.workbench.bidmonitor_workbench.manage backup --destination /var/backups/bidmonitor --retention 7
python -m apps.workbench.bidmonitor_workbench.manage verify-backup /var/backups/bidmonitor/snapshot-时间戳
python -m apps.workbench.bidmonitor_workbench.manage restore /var/backups/bidmonitor/snapshot-时间戳 --destination /var/lib/bidmonitor-restored
```

应使用对应实例的数据目录环境变量运行命令（见 `deploy/workbench.env.example`）。恢复命令要求目标目录不存在，校验后才写入新目录，不覆盖正在使用的数据。恢复后原有登录会话全部失效。切换前停止业务服务，在新目录启动并验证记录和账号，再修改数据目录配置。保留原目录供回退。

本地快照不能防止整机/磁盘丢失。部署方应指定独立存储或异地备份目的地，并按数据保密要求配置访问及加密。交付工具不会在未配置目标时向外发送客户数据。

## 监控与运维

```bash
systemctl status bidmonitor bidmonitor-gateway
systemctl list-timers 'bidmonitor-*'
journalctl -u bidmonitor -u bidmonitor-monitor -u bidmonitor-backup
```

应用每 30 秒更新私有心跳，每分钟检查服务可达、心跳是否过期、采集是否超过 20 分钟不推进、剩余磁盘是否不足 1 GB、26 小时内是否存在完整备份。异常监控返回非零状态并写入系统日志，可接入部署方现有监控。最终部署验收完成后，执行 `python -m apps.workbench.bidmonitor_workbench.ops --begin-observation --backup-root /var/backups/bidmonitor` 开始一次 72 小时稳定性观察。该命令不会覆盖已有观察起点，维护期间的原始日志仍保留。监控结果同时保存在私有的 `monitor-history.jsonl` 中，可通过 `python -m apps.workbench.bidmonitor_workbench.ops --report-only` 查看 72 小时观察结果；时间不足、样本缺失或检查失败都不会标为通过。该观察不替代来源质量验收或外部网络可用性监控。外部短信/邮件/webhook 默认未启用，不会自动发消息。

访问日志记录请求 ID、方法、接口路径、状态和耗时；不记录查询参数和请求正文。应用文件日志按 10 MB 轮转，保留 5 份。审计库记录登录、账号操作和业务写入。审计属于实例内可追溯记录，不宣称具备外部防篡改存证能力。

磁盘、采集成功率、公告新鲜度、备份状态及慢请求需要运维持续关注。来源网站变化需维护适配器，不保证第三方网站永久可用。

## 升级与回退

每个版本使用独立代码及虚拟环境，依赖在 `deploy/requirements.lock` 中锁定并附带哈希。升级前生成完整备份，停机后运行迁移；索引首次创建需要时间。切换 `current` 后启动服务。安装器保存 `previous` 指向上一版本，并在安装异常时尝试恢复原代码链接。

本轮迁移添加列、索引、触发器和全文检索表，不删除公告、线索及跟进记录。回退代码前必须确认旧版本兼容新数据库中的触发器及函数。无法确认时，将升级前备份恢复到新目录，再切换代码和数据配置。不要直接覆盖现有库。

## 上线验收门槛

- 匿名请求不得读取业务数据或修改采集设置；三种角色权限、CSRF、会话失效和密码修改测试通过。
- 真实数据下的首页初始化、搜索和行业筛选性能通过交付报告；明确报告并发数、请求样本及环境，不以单机结果承诺无限并发。
- 对备份执行校验，并在新目录恢复，核对公告数量、账号、搜索和会话撤销。
- 确认定时备份、监控和服务自动启动有效；确认外部备份目标及告警接收方。
- 对拟对客户承诺的来源进行原文抽查和持续观测，明确来源范围及数据更新目标。完成 72 小时稳定性观察后再作生产可用性验收。
- 由部署方确认域名、TLS、容量、数据使用授权、保留期限和对客户的服务条款。本交付不代替这些商业/运营确认。

功能和隔离测试可重复运行：

```bash
python -m pip install --require-hashes -r deploy/test-requirements.lock
python -m unittest discover -s tests -q
node --check apps/workbench/bidmonitor_workbench/web/assets/app.js
python scripts/build_release.py --destination dist
```

本项目原有 README 声明 MIT 许可。交付中保留原项目归属与依赖清单；第三方公告的权利和使用方式需单独确认，不从软件许可推导公告再分发授权。
