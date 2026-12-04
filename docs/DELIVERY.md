# BidMonitor 企业独立部署版 2.1

交付范围是一个企业或团队的独立实例。多人共享本实例的公告、成员和线索数据；登录账号具有管理员、成员、只读三种角色。不同企业应分别部署和使用独立数据目录。本版本未实现多租户、订阅计费或支付功能。本交付为 Linux 服务源码包，Windows 和手机可用浏览器访问；此前下载的 Windows 2.0 免安装包不会自动获得本轮服务端升级。

## 访问和日常使用

通过交付的 HTTPS 地址登录。管理员使用本机私有文件或安装时指定的初始密码，首次登录后在右上角“账号”中修改。初始密码不随发布包分发，不存在通用默认密码。管理员在“数据与成员”中创建同事的账号，并通过可信渠道交付初始密码。

- 管理员：管理账号、成员、采集来源、采集模式，查看健康状态和操作审计，正常处理线索。
- 成员：搜索和导出公告，录入项目，加入线索并记录跟进；不能改采集计划或管理账号。
- 只读：查看公告与团队业务数据、导出；不能写入或控制采集。只读账号也应只发给有权查看本企业数据的人员。

**团队账号的公告来源权限**

成员和只读账号可以检索公告。用户在目标公告申请原文权限，管理员按账号、公告和申请号核对实际收款，然后在“数据与成员”批准该条申请。用户刷新后可以打开该公告原文，同一账号在其他浏览器登录也能查看。其他公告仍需分别申请。管理员可以撤回已批准的权限，撤回会影响后续查看和导出。收款及退款在运营方的收款渠道处理。

账号停用、角色变更、密码重置立即撤销该账号的全部会话。主动退出会撤销当前会话。会话有效期 12 小时，Cookie 使用 Secure、HttpOnly 和 SameSite=Strict；写入接口校验会话对应的 CSRF token。密码使用带独立随机盐的 scrypt（N=131072,r=8,p=1），不保存明文。登录失败达到阈值后暂时限制尝试。密码、会话 token、联系人内容和请求正文不进入访问审计。

## 数据和连续采集

标讯搜索主界面的“服务已运行”显示后台本次启动后的时长，每秒更新。刷新网页或重新登录会继续显示同一次服务的时长。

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

   安装器使用独立的 `bidmonitor` 系统账号；代码位于 `/opt/bidmonitor/releases/2.2.2`，配置位于 `/etc/bidmonitor/workbench.env`，数据位于 `/var/lib/bidmonitor`。密码通过终端隐藏输入。自动化安装可以传入仅管理员可读的 `--admin-password-file`，禁止将密码直接放在命令行。
3. 安装器按锁定版本和包哈希安装依赖，备份已有数据、执行添加式数据库迁移，并安装主服务、网关、备份和监控定时器。同版本目录不会被覆盖。
4. 将域名解析到服务器，配置 HTTPS 入口。`deploy/Caddyfile` 提供 Caddy 示例，将 HTTPS 请求转发至 `127.0.0.1:18768`。配置中的域名必须与 `BIDMONITOR_PUBLIC_ORIGIN` 完全一致。不要把 8765 或 18768 端口直接开放到公网。TLS 入口由部署方配置，不会擅自覆盖已有的反向代理或其他网站。
5. 执行下文验收，再邀请真实用户登录。正式服务应使用专用服务器；本机 Tailscale 体验地址不提供生产可用性承诺。

密码和会话库为独立的 `security.db`。业务数据库和账号库均在私有数据目录，不纳入源码包。服务具有只读系统/代码目录、受限可写数据目录、独立临时目录和资源限制。

## 智能预警

管理员在「数据与成员 → 智能预警」管理联系人。模型、邮件、企业微信、短信与语音电话的配置及外发开关见[智能预警配置](ALERTS.md)。

## 重点栏目试点

重点复查使用已核验的 20 个官网栏目，配置位于 `apps/workbench/bidmonitor_workbench/collectors/priority_channels.json`。实例需已有相应的来源登记。常规轮询继续处理原有来源。重点服务复用业务库的入库和去重逻辑，使用独立 SQLite 文件记录各栏目进度、待提交批次、复查记录和观测指标。实例暂停持续采集、停用来源或进入限流冷却后，重点服务也会避让。

标准 Linux 安装后，在工作台开启持续采集，并由管理员执行 `systemctl enable --now bidmonitor-priority.service bidmonitor-priority-audit.timer` 启用试点。采集服务持续运行，核对报告每小时更新一次。以下命令用于手工运行或查看统计。

```sh
python -m apps.workbench.bidmonitor_workbench.priority_collector --database /var/lib/bidmonitor/data/bids.db --state /var/lib/bidmonitor-priority/pilot.db
python -m apps.workbench.bidmonitor_workbench.priority_collector --state /var/lib/bidmonitor-priority/pilot.db --report
python -m apps.workbench.bidmonitor_workbench.priority_audit --database /var/lib/bidmonitor/data/bids.db --state /var/lib/bidmonitor-priority/pilot.db --config apps/workbench/bidmonitor_workbench/collectors/priority_channels.json --output /var/lib/bidmonitor-priority/audits
```

每个栏目的目标间隔为 5～15 分钟，首次从 10 分钟起步。近期有新的首页公告时缩短间隔，连续安静时逐步延长。遇到排队、限流、错误或主任务正访问同站时，实际间隔会延长。通用列表识别工程类澄清、修改等公告，并保留结果类过滤。只有能识别官网公开分页入口的栏目才会翻页。首次最多读 3 页建立基线，后续查新每次最多读 9 页，每天安排一次更深的复查，未完成的分页留待后续轮次。运行报告逐栏标出分页范围。需要动态表单而尚未适配的栏目仅复查首页，在两次检查之间滑出首页的公告可能遗漏。部分网站支持条件 GET，返回 304 时可沿用已验证的首页正文继续检查后续页。

每个栏目有一条独立的核对规则，从官网首页提取最多 10 条公开的标题、日期和原文链接。定期运行 `priority_audit` 会取最近一小时的官网样本，到业务库逐条核对，生成已收录原文、同标题同日待核实和未匹配三个计数。官网禁止缓存或使用与会话有关的响应时，只留提取出的公告条目。缺少样本或页面结构改变会单列为核对失败。

仅有可信发布时间的新增公告才参与延迟统计。深圳港集团和中盐集团的列表只显示日期，程序在首轮基线建立后，每次检查最多额外读取一篇当天首次看到的首页公告，从已核实的官网正文字段取时分。报表中另列首次基线、补采、只给出日期的公告及可计时样本数。内部报告“重点栏目复查.html”可直接在本机打开，旁边的逐条 CSV 保留原文链接。备份时将试点状态库及其旁边的 `.pages` 文件和业务库一起保存。

## 共用服务器公告库

团队账号在同一工作台登录后，共用同一个公告库。按条授权记录保存在账号库中。既有公告和后续入库的公告均可检索，管理员审核通过后，该账号可查看对应公告的来源链接。

在采集服务器上另外核验普通账号体验时，指定现有业务库路径和独立的验证账号库。以下命令启动本机只读入口，采集由原服务继续负责。验证账号须在指定的账号库中创建。

```sh
BIDMONITOR_WORKBENCH_HOME=/var/lib/bidmonitor-review \
BIDMONITOR_SECURITY_DB=/var/lib/bidmonitor-review/data/security.db \
python run_workbench.py --port 18772 --shared-library /var/lib/bidmonitor/data/bids.db
```

### 保持原采集进程运行并升级网页

登录工作台可用 `--external-collector /实际路径/bids.db` 连接正在采集的业务库。网页和采集进程共用原账号库 `BIDMONITOR_SECURITY_DB`。网页进程支持团队跟进与公告解锁。网关的 `BIDMONITOR_UPSTREAM` 指向新网页，`BIDMONITOR_COLLECTION_UPSTREAM` 指向原采集服务的回环 HTTP 地址。运行在用户级 systemd 下时，将网页的 `BIDMONITOR_COLLECTOR_USER_UNIT` 设为原采集单元名，即可显示采集进程的运行时长。

首次运行新版会为历史公告分批生成可公开的标题摘要。普通账号在搜索、详情与导出中看到相同的摘要。管理员核款批准后，只有获批账号能看到对应公告的原题、单位和来源链接。取消授权后恢复摘要。

## 客户公告预览

从发布目录运行 `python -m apps.workbench.bidmonitor_workbench.customer_preview`。客户服务默认监听 `127.0.0.1:18771`。沿用原实例的 `BIDMONITOR_WORKBENCH_HOME` 或指定 `BIDMONITOR_DB` 指向业务库，客户服务通过只读连接展示采集公告。团队管理入口独立运行。平台所在地使用来源登记资料；只能确认省份时显示省份，无法确认时显示“待核实”。

默认仅提供预览。在受控运营环境开通按条人工核款，可另设 `BIDMONITOR_CUSTOMER_ACCESS_DB` 指向私有目录中的独立 SQLite 文件，再启动客户服务。客户用原浏览器取得申请号。运营人员向收款方核实实收后，在本机执行以下命令，授权该浏览器访问这一条公告原文。清除浏览器数据或换设备后需重新核对申请。申请号用于工作人员查找申请。此流程不发起收款。应将独立授权库纳入相应备份。

```sh
python -m apps.workbench.bidmonitor_workbench.customer_receipts \
    --database /var/lib/bidmonitor-customer/access.db confirm 实际申请号 --payment-verified
```

公网部署时设置 `BIDMONITOR_PUBLIC_ORIGIN` 为客户 HTTPS 源地址。按路径提供预览时使用 `BIDMONITOR_CUSTOMER_PREFIX=/notices`。付费客户环境应仅向客户开放预览服务，团队后台供运营人员通过私有入口使用。

## 采集中断后的恢复

已提交的公告、线索和跟进记录保存在实例数据目录的 `data/bids.db`。进程异常退出或电脑关机后，使用原来的数据目录启动即可读取这些记录。启用连续采集时，后台服务会自动接着处理未完成的来源，电脑关机期间暂停。

从 2.1.3 开始，自动采集每轮的待处理来源和完成状态也保存在业务库里。处理到一半的来源会重试。提供分页或日期游标的来源可以使用上一次已保存的位置，其他来源可能重读部分页面。相同公告按原始链接去重。旧版升级时只能利用留在磁盘上的进度证据，状态不确定的来源会重新检查。

## 备份与恢复

每天备份业务库、账号库以及已创建的预警库（账号库同目录的 `alerts.db`），分别生成 SQLite 一致性快照，进行 `quick_check` 和 SHA-256 校验，成功后才发布快照目录。默认保留最近 7 个完整快照。失败产生的临时目录不会被当成成功备份。定时器只轮转该工具创建的 `snapshot-*` 目录，不删除原有手工备份。

```bash
python -m apps.workbench.bidmonitor_workbench.manage backup --destination /var/backups/bidmonitor --retention 7
python -m apps.workbench.bidmonitor_workbench.manage verify-backup /var/backups/bidmonitor/snapshot-时间戳
python -m apps.workbench.bidmonitor_workbench.manage restore /var/backups/bidmonitor/snapshot-时间戳 --destination /var/lib/bidmonitor-restored
```

应使用对应实例的数据目录环境变量运行命令（见 `deploy/workbench.env.example`）。恢复命令要求目标目录不存在，校验后才写入新目录，不覆盖正在使用的数据。恢复后原有登录会话全部失效。预警联系人及规则会保留并停用。管理员核对收件人后可重新启用，从当时新入库的公告继续通知。旧版双库快照仍可恢复。切换前停止业务服务，在新目录启动并验证记录和账号，再修改数据目录配置。保留原目录供回退。

本地快照不能防止整机/磁盘丢失。部署方应指定独立存储或异地备份目的地，并按数据保密要求配置访问及加密。交付工具不会在未配置目标时向外发送客户数据。

## 公网体验环境

设置 `BIDMONITOR_DEPLOYMENT=demo` 后，登录页和工作台会显示公网体验提示。网关亦支持此设置，可在采集进程运行期间单独切换。客户正式实例使用独立数据目录及新建账号库。公开演示中的联系人、笔记和账号会由该实例成员共享，体验时请只浏览公开资料。如需迁移公告，请单独核对业务数据和使用范围。

## 监控与运维

```bash
systemctl status bidmonitor bidmonitor-gateway
systemctl list-timers 'bidmonitor-*'
journalctl -u bidmonitor -u bidmonitor-monitor -u bidmonitor-backup
```

应用每 30 秒更新私有心跳，每分钟检查服务可达、心跳是否过期、采集是否超过 20 分钟不推进、剩余磁盘是否不足 1 GB、运行版本、调度线程，以及 26 小时内双库备份的实际文件大小和清单完成时间。异常监控返回非零状态并写入系统日志，可接入部署方现有监控。最终部署验收完成后，执行 `python -m apps.workbench.bidmonitor_workbench.ops --begin-observation --backup-root /var/backups/bidmonitor` 开始一次 72 小时稳定性观察。每版使用独立的 commissioning 文件，观察起点按实际启动时间计算，维护期间的原始日志仍保留。监控结果同时保存在私有的 `monitor-history.jsonl` 中，可通过 `python -m apps.workbench.bidmonitor_workbench.ops --report-only` 查看 72 小时观察结果；时间不足、样本缺失或检查失败都不会标为通过。该观察不替代来源质量验收或外部网络可用性监控。要求持续采集的实例可对监控服务设置 `BIDMONITOR_REQUIRE_CONTINUOUS=1`，采集配置被关闭时检查即失败。外部通知需部署方接入。

访问日志记录请求 ID、方法、接口路径、状态和耗时；不记录查询参数和请求正文。应用文件日志按 10 MB 轮转，保留 5 份。审计库记录登录、账号操作和业务写入。审计属于实例内可追溯记录，不宣称具备外部防篡改存证能力。

磁盘、采集成功率、公告新鲜度、备份状态及慢请求需要运维持续关注。来源网站变化需维护适配器，不保证第三方网站永久可用。

## 升级与回退

每个版本使用独立代码及虚拟环境，依赖在 `deploy/requirements.lock` 中锁定并附带哈希。升级前生成完整备份，停机后运行迁移；索引首次创建需要时间。切换 `current` 后启动服务。安装器核对新版本就绪状态，保留 previous 链接，并在激活失败时尝试恢复原服务定义和旧进程。现有实例若自定义了存储路径，需核对备份及迁移目标后制定相应的切换步骤。

从早于 2.1 的版本迁移会添加列、索引、触发器和全文检索表，不删除公告、线索及跟进记录。回退代码前必须确认旧版本兼容新数据库中的触发器及函数。无法确认时，将升级前备份恢复到新目录，再切换代码和数据配置。不要直接覆盖现有库。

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
