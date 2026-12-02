# OpenPaper 维护与代码审查记录

日期：2026-12-01，Asia/Shanghai。检查对象为腾讯云服务器
`/home/ubuntu/OpenPaper` 的源码、运行容器和实际生产数据卷。

## 当前状态

| 项目 | 检查结果 |
| --- | --- |
| 架构 | FastAPI + React + SQLite/FTS5；独立 worker；Nginx 网关 |
| 检查时运行时间 | Web、worker 约 54 天，重启计数均为 0 |
| 论文总记录 | 93,623；2020–2026 年 |
| 检索范围内论文 | 92,169；12 个会议来源 |
| 范围内有摘要 | 91,949，约 99.76% |
| 范围内缺失摘要 | 220；其中 MICRO 169 |
| 稳定标识 | 93,623 个唯一 paper_id，无缺失 |
| 摘要来源地址 | 范围内有摘要的记录均有 abstract_source_url |
| 最近自动任务 | 12 月 1 日 03:00–03:05 的三个任务均完成 |
| 数据库 | 1,045,815,296 字节，WAL 模式 |
| 原有备份 | 数据卷内保留最近 7 份每日备份，均在同一台服务器 |
| 服务器资源 | 根分区使用约 48%；检查开始时可用磁盘约 30 GB |

实际生产库是 Docker 卷 `openpaper_openpaper-data` 内的
`papers/openpaper.sqlite3`。项目目录下 `data/papers/openpaper.sqlite3`
是初始化副本，不能用它判断当前数据状态。

全库与检索范围是两种统计口径：全库 92,546 条有摘要，覆盖率约
98.85%；另有 1,454 条记录不在检索范围内。范围内统计仍需与用户设置的
启用来源、年份范围一致。

## 本轮修复

1. **周期检查重复执行迁移，优先级 P1。**
   原 `_next_due_job()` 每 30 秒调用 `get_system_settings()`，后者执行
   schema 初始化、论文补全扫描和触发器重建。增加只读
   `get_runtime_settings()`，轮询只查询设置与任务记录。
   Web 的设置、每日更新 GET 路径在应用启动初始化后也跳过迁移。
2. **长任务锁不会续期，优先级 P1。**
   原锁在 6 小时后可被另一个执行器接管，但历史最长摘要任务约 43 小时。
   现在运行中每 60 秒按 owner 更新心跳；正常结束和异常结束均停止心跳并释放锁。
   启动阶段写入 job_runs 失败时也释放锁，并将尚未启动的手动请求恢复为 pending。
3. **健康检测固定返回成功，优先级 P2。**
   `/api/health` 现在通过只读连接检查 papers 与核心设置记录；数据库消失、
   无法读取或核心设置缺失时返回 503，不会误建一个空库。
   该接口是基本数据库就绪检查，不替代完整性检查、FTS 校验或 worker 新鲜度监控。
4. **容器日志无限增长，优先级 P2。**
   Web、worker、初始化容器及网关配置每份日志 10 MB、最多 3 份。
5. **部署与复核材料。**
   增加只覆盖后端源码的 `deploy/Dockerfile.maintenance`，使用原生产镜像的
   Python 依赖与已构建前端。构建上下文排除虚拟环境、历史 worktree 和网关凭据文件。
   本地源码副本也添加了网关凭据的 Git 忽略规则。

## 验证证据

- 修复前：159 项后端测试通过。
- 修复后：166 项测试在 Windows/Python 3.10 和生产同版本 Linux/Python 3.12
  镜像内均通过。Linux 测试容器禁用了网络，没有挂载生产数据卷。
- 新回归覆盖：轮询只读、长任务续期排他性、执行期间心跳、启动失败释放锁、
  数据库消失后健康检测、核心表缺失、其他写事务期间 GET 接口仍可读取。
- 生产库 `PRAGMA quick_check` 返回 `ok`。
- 使用 SQLite 在线备份 API 生成维护快照；快照 quick_check 返回 `ok`，
  FTS5 `integrity-check`（包含外部内容一致性）通过，foreign_key_check 无结果。
- 在快照副本上验证登录保护、登录、健康检查、设置、更新摘要、facets、
  搜索和论文详情。`network measurement` 命中 410 条；该数字只用于检查功能，
  不代表该研究方向的文献覆盖率。
- Compose 配置校验通过；保留原有依赖版本，未执行前端重新构建。
- 已发布到生产：Web、worker 使用维护镜像，网关已重建；三个容器均在运行，
  日志轮转参数已通过 Docker inspect 验证。
- 发布后通过真实 HTTP 请求验证健康检查、设置、每日更新、facets、检索和详情；
  网关首页及健康检查返回 200，未登录搜索和设置返回 401。
  线上 facets 确认 92,169 / 91,949 的范围内论文和摘要数量。
- 发布后观察超过一个 30 秒轮询周期，数据库 schema_version 保持不变；
  全库记录数、范围内记录数和摘要数量与维护前一致。
- 测试存在原有 Starlette/httpx 弃用提示；本轮没有升级该依赖组合。

同一服务器、同一数据库副本、单 CPU 容器中的三次周期检查：

| 版本 | 三次耗时（毫秒） | 中位耗时 | 三次写入/DDL 语句数 |
| --- | --- | --- | --- |
| 修复前 | 9939.274、1076.976、1077.330 | 1077.330 | 123 |
| 修复后 | 4.728、4.063、4.000 | 4.063 | 0 |

这是一次小样本对比，首个样本含冷缓存影响，不能据此推算整体服务吞吐。

## 保留的后续问题

- **P1：公网访问仅提供 HTTP 80。** 当前有登录保护，但公网传输没有 TLS。
  新增 agent 凭据前应使用 SSH 隧道或配置 HTTPS；不能把可长期使用的凭据直接放进
  明文公网请求。这里是实际监听端口与 Nginx 配置的检查结论。
- **P2：进程被强制终止后的任务恢复仍不完整。** 本轮修复了正常执行期间续期与
  Python 异常路径；SIGKILL/断电后，running/claimed 记录仍需持久化 owner、
  claimed_at 和租约恢复策略。恢复应先确认旧执行器失效，不能直接清空所有任务锁。
- **P2：备份都在同一台机器。** 本轮快照验证的是本机可恢复性；后续应增加异机备份
  与定期恢复演练。
- **P2：常规完整构建的 Python 依赖未锁定。** requirements.txt 为版本范围，未来
  全量重建会改变依赖；应独立进行锁定、升级和兼容性验证。
- **Agent 接口缺口。** 目前依赖浏览器会话；详情路由仍使用可变化的 dblp_key；
  搜索只提供单年、关键词/作者二选一、网页分页；响应包含较多 UI 字段。
  参见 [agent 接口设计](agent-api-design-2026-12-01.md)。

## 发布及回滚

维护材料：`/home/ubuntu/OpenPaper-maintenance/20261201/`。

- `source-before.tgz`：本轮修改前的源码和配置。
- `database-before.sqlite3`：在线生成且校验通过的维护快照，权限 0600。
- `images-before.txt`：修改前容器的镜像 ID。
- `source-patched.tgz`、`staging/`：已测试的修复源码。
- `rollback.sh`、`rollback-images.yaml`：恢复本轮源码、配置与原镜像。

维护镜像为 `openpaper:maintenance-20261201`；原 Web、worker 镜像分别保留为
`openpaper:pre-maintenance-20261201` 和 `openpaper:worker-pre-maintenance-20261201`。
已部署镜像 ID 为
`sha256:20cea3c26256f9d9cd3a4a9d4ebdd217e12b82edd06bbd040c255a0c2fe4332b`。

如需回滚本轮代码，在确认当前没有采集任务运行后执行：

```sh
sh /home/ubuntu/OpenPaper-maintenance/20261201/rollback.sh
```

脚本恢复代码和容器，不自动覆盖生产数据库。数据库恢复是独立操作，避免抹去维护后
新采集的记录。在线备份方式依据 [SQLite Backup API](https://www.sqlite.org/backup.html)。

## 后续目录修复上线：2026-12-01 23:05

已完成分类、会议归属、62 组重复及跨年展示修复，并部署对应的采集、检索和前端代码。
本地和生产 Python 3.12 环境均通过 183 项测试，前端构建通过。完整离线重放覆盖
77,096 条 DBLP 记录与 12 个官方来源，重复重建数与分类／范围变化均为 0。
正式库 93,623 → 93,561 条，18 条收藏保留，62 个旧 ID 均通过实际 HTTP 检查。
默认研究论文＋Position 为 90,878 篇，其中 90,697 篇有摘要。

当前镜像 `openpaper:catalog-repair-20261201`，Web 与 worker 实际运行镜像均为：
`sha256:8fe799fa2cbce67b207038b5416fb7647088aeeed62927ee7d0c52df4113c447`。

本轮备份与回滚文件位于 `/home/ubuntu/OpenPaper-maintenance/20261201-catalog-repair/`：

- `database-before.sqlite3`：开始修复前的在线快照。
- `database-pre-apply.sqlite3`：停止 Web／worker 后、实际应用前的完整备份，权限 0600。
- `source-before.tgz`：修改前源码；旧镜像 `openpaper:maintenance-20261201` 保留。
- `production-report.json`、`replay-verified-report.json`：实际应用与完整重放结果。
- `rollback.sh`：恢复本轮之前的源码、镜像和完整数据库；会先保存回滚前的数据库。

整库回滚命令为：

```sh
sh /home/ubuntu/OpenPaper-maintenance/20261201-catalog-repair/rollback.sh --restore-pre-repair-snapshot
```

整库回滚会还原本次修复之前的状态。若上线后已有新收藏或采集数据，应先从脚本保存的
`database-before-rollback-*.sqlite3` 核对并迁移这些后续变更。
具体规则、逐组清单和未决来源问题见 [收录审计与修复报告](coverage-audit-2026-12-01.md)。

## 2026-12-02：业务库只保留正式论文

按用户进一步明确的要求，业务库只保留所选会议的正文论文；此前保留其他类型并筛选的方案不再适用。
当前口径为主会研究论文和正式 Position；oral/poster 展示形式不影响正式论文收录。
Demo 说明、学生摘要、期刊展示、各类报告、附属目录和未选定的同场会议均不进入
本库正文集合。这是本库范围选择，不等同于否认其他分轨可能发表短论文。
例如 AAAI 官方明确说明 demo 会有 proceedings short paper，仍按本库主会研究／Position
范围排除：[AAAI-26 Demonstration Program](https://aaai.org/conference/aaai/aaai-26/aaai-26-demonstration-program/)。

已从业务库清出 2,683 条，93,561 → 90,878；18 条收藏保留，62 个已归并真实论文的
旧 ID 仍可访问。被清出的记录和关联数据仅在独立备份中留存。采集层在写入前
检查类型、主会目录及来源归属；`ingestion_exclusions` 只记录拦截标识和原因，
不存题名、摘要或作者。明确的官方分轨证据也可纠正并移出先被 DBLP 误收录的条目。
仅标题相同不足以触发移除。Position 标题不再绕过主会目录范围检查。

界面移除了类型和年份口径选择，只保留关键词／作者、会议、年份。
官方已录用但 DBLP 尚未更新的正式论文标为“已录用”。

Windows 与生产 Python 3.12 环境均通过 200 项测试。完整缓存重放覆盖 77,096 条
DBLP 元数据与 28,090 条官网观察，保持论文 ID 集合和分类不变，未重新收录排除项。
另针对 188 条已有 DBLP 记录的 Position 检查了目录规则；已录用的其他 Position
保持官方来源证据。实际 HTTP 验证包括登录、仅论文检索、排除项 404、旧论文链接、
收藏和新前端资源。初始化用的 seed 数据库已备份并更新为清理后的数据。

运行镜像为 `openpaper:paper-only-20261202`：
`sha256:612db98b1ab3feeb213ebeaf6e5bcf19bbd9ca6630c198504bc8bee1d4f8d670`。

本轮备份目录（按开始处理日期命名）：
`/home/ubuntu/OpenPaper-maintenance/20261201-paper-only/`。
其中 `database-pre-apply.sqlite3` 为实际清理前备份，`removed-records/` 保存逐条归档，
`seed-before.sqlite3` 保存旧初始化副本，`source-before.tgz` 保存旧源码。

需要整库回滚时，先核对后续用户变更，再执行：

```sh
sh /home/ubuntu/OpenPaper-maintenance/20261201-paper-only/rollback-paper-only.sh --restore-pre-cleanup-snapshot
```

脚本先保存回滚前的业务库，再恢复旧库、seed、源码和原镜像。
明细见 [排除记录清单](audits/2026-12-02/paper-only-exclusions.csv) 和
[验证结果](audits/2026-12-02/paper-only-verification.json)。

## 2026-12-02：收录标签只表示过渡状态

将此前的“已录用”卡片标签恢复为“预收录”，并增加悬停说明：已经获会议官方录用，
完整题录仍在核验；核验完成后自动取消标记。原有条件仍是
`publication_status == 'provisional'`，DBLP 题录匹配完成后变为 `published`，
正常论文无收录状态标签。没有新增常驻“已收录”标签，也没有按时间假定核验完成。

验证了预收录与 DBLP 记录归并后的状态迁移测试，TypeScript/Vite 构建通过。
线上状态一致性检查为 0 条“已有 DBLP key 仍为 provisional”的记录。
本次仅更新 Web 前端，worker 继续使用相同后端版本，未修改论文数据。

Web 镜像为 `openpaper:labels-20261202`：
`sha256:043c6fad1a41c0176442c3dede51d4570c4e3d4495ff384dc0d97b996f3121e3`。
旧前端及镜像信息保存在 `/home/ubuntu/OpenPaper-maintenance/20261202-labels/`。

## 2026-12-02：会议选择与检索排序

左侧支持按方向整组选取、逐会议多选和“仅看”单个会议，并显示当前选择范围。
“全部会议”只清除会议限制，保留关键词、年份和排序；“重置检索”才重置全部条件。
移动端抽屉使用相同操作。翻页后滚动到结果区，避免回到随机推荐区域。

结果支持相关度、年份从新到旧、年份从旧到新和最近内容更新四种排序。
关键词检索默认按相关度；浏览和作者检索默认按年份从新到旧。
移除了选择会议时隐式置顶今日更新的行为；更新标记仍可显示。
排序保存在 URL 中。`/api/search` 新增 `sort` 参数并返回实际生效的排序；
不支持的参数返回 400，没有可检索关键词时相关度排序回退到年份从新到旧。
各排序使用稳定的论文 ID 作为最后一项比较条件，保证分页顺序稳定。

验证：212 项 Python 测试通过，TypeScript/Vite 构建通过；Edge 浏览器完成桌面和
390px 手机视口的整组选、单选、多选、清除范围、排序、翻页重置和 URL 刷新检查。
生产库只读验证中，安全四会的 `trusted execution` 在四种排序下均为 178 篇，
查询约 20–40ms；全库浏览／最近更新约 0.6s。实测认证、HTTP 排序参数、无效参数
400、网关和前端资源均正常。库中仍为 90,878 篇，未扩充会议范围或迁移论文数据。

Web 镜像为 `openpaper:search-controls-20261202`：
`sha256:e37f3a0c2c378e0ffae32c889c2f9fd03c69a45e2c7f8259420dcc8d956932e3`。
主前端资源为 `/assets/index-ivWfTU_z.js`。
本轮只切换 Web；worker 的采集逻辑不涉及此次排序改动。
旧源码、前端和 Web 镜像记录保存在
`/home/ubuntu/OpenPaper-maintenance/20261202-search-controls/`。
其中 `rollback.sh` 恢复旧源码与 Web 镜像并刷新网关，不回滚数据库。
