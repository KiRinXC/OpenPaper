# OpenPaper agent 接口改造建议

## 当前决定：优先通过 SSH 直接查询

2026-12-01 用户进一步确认：目前由已有 SSH 权限的 agent 登录服务器，直接查询实际
生产数据库即可。API、独立 token 和 MCP 暂不安排开发；下面的接口设计保留为未来
确实需要向无 SSH 权限的客户端或公众提供服务时的备选。

默认工作方式为 `ssh tencent` → 运行容器内的只读 SQLite/现有检索函数 → 按需读取
题录、摘要和来源 → 在 agent 侧完成筛选与调研。查询实际 Docker 数据卷中的库，
不使用项目目录里的初始化副本；读取使用 `mode=ro`，不调用迁移、采集或全库导出命令。
不需要建立本地 HTTP 隧道、配置 MCP 或复制整库。维护范围仍限于题录和摘要。

公共 API 在技术上可以向所有人开放；它是另一个共享使用场景，不是当前工作的前置条件。

日期：2026-12-01，第二版。用户已确认先完成设计与接入方法，并限定为题录与摘要服务。
状态：设计稿；新 HTTP 路由、只读 token 和 MCP 适配器尚未实现或开放。
首期复用现有 SQLite/FTS5 与 FastAPI，同时兼容通用 agent 与自研程序。

配套材料：[接入说明](agent-access-2026-12-01.md)、
[OpenAPI 契约](api/openpaper-agent-v1.openapi.json)。OpenAPI 是待实现契约，不是线上 API 清单。

## 使用目标与数据边界

用户给出研究方向、时间范围和关注点，agent 拆分检索问题，找出候选论文，批量读取
摘要并比较，最终输出附有可追溯引用的调研结果。OpenPaper 负责提供结构化资料和
检索证据；研究问题拆解、阅读和综合由调用方 agent 完成。

当前库主要存储题录、摘要、作者机构、链接及来源记录，没有可直接阅读的论文全文
或按页划分的正文片段。维护范围明确为题录、摘要、作者机构、来源与外部链接；
不规划 PDF 下载库、正文解析、全文切块或全文向量索引。PDF/出版社 URL 只作为外部链接保存。
当前来源仅覆盖配置中的 12 个 AI、安全、体系结构会议。
接口必须把范围和缺口返回给 agent；库内无结果不意味着整个研究领域没有相关论文。

例如研究方向若需要 IMC、SIGCOMM、NSDI 等来源，应另行扩展 venues 配置及相应
采集适配器，并核对历史数据覆盖；仅增加 agent 路由不能补足资料来源。

## 结构

```mermaid
flowchart LR
    A[外部研究 agent] --> B[MCP 工具适配]
    C[自研程序] --> D[版本化 HTTP API]
    B --> D
    D --> E[统一查询服务与响应模型]
    E --> F[SQLite 元数据与 FTS5]
    G[现有采集 worker] --> F
```

查询服务可落在 `openpaper/agent_service.py`，响应与参数模型放在
`openpaper/agent_models.py`，HTTP 路由放在 `openpaper/agent_api.py`，
本地 stdio MCP 适配放在 `openpaper/mcp_server.py`，调用该 HTTP API；
后续服务器上的远程 MCP 入口也复用同一查询服务，避免两套检索结果不一致。
现有 `search.py` 的 SQL、作者与机构加载逻辑可以抽取复用，但不要直接复制整套 UI 响应。

## 首期工具和 HTTP 契约

| MCP 工具 | 建议 HTTP 路径 | 用途 |
| --- | --- | --- |
| `get_library_status` | `GET /api/agent/v1/status` | 年份、来源、数量、摘要覆盖、最后采集时间及失败来源 |
| `search_papers` | `POST /api/agent/v1/search` | 方向检索与组合过滤，返回精简候选和命中证据 |
| `get_paper` | `GET /api/agent/v1/papers/{paper_id}` | 按稳定 ID 读取完整题录、摘要和来源 |
| `get_papers` | `POST /api/agent/v1/papers/batch` | 最多 20 篇批量读取，逐条返回 missing/out_of_scope 状态 |
| `export_citations` | `POST /api/agent/v1/citations` | 按选定 ID 导出 BibTeX 或 CSL-JSON |

这五个工具均为论文数据只读操作，POST 仅用于承载结构化查询或 ID 列表。
权限固定为 `papers:read`；不包含任意 SQL、设置修改或采集任务控制。
调研记录先保存在调用方，需要共享时再增加独立研究工作区。

建议搜索请求示例：

```json
{
  "query": "network measurement",
  "query_mode": "all",
  "filters": {
    "year_from": 2023,
    "year_to": 2026,
    "venues": ["USENIX Security", "CCS"],
    "has_abstract": true
  },
  "sort": "relevance",
  "limit": 20
}
```

- 同时支持年份区间、多个来源、关键词与作者组合、是否有摘要、发表状态。
- `all` / `any` / `phrase` 使用结构化参数，由服务生成安全的 FTS 表达式；
  参数化 SQL 并限制查询长度、词数、返回数量和响应体积。
- 初期使用 FTS5/BM25；agent 可将中文方向拆成英文术语、同义词和多个子问题，
  去重后合并结果。现有接口将词拆成 AND 前缀查询，不支持完整自然语言问答。
- 研究搜索按相关性排序，并以 paper_id 作稳定次序；不要继承 UI 中按“今日更新”
  插队的规则。明确 BM25 原始分数越小越相关，或返回定义清楚的归一化字段。
- 初次检索生成 `search_id`，暂存前 1,000 条的排序 ID、分数和搜索摘要字段；
  不缓存全文，也不持有跨 HTTP 请求的 SQLite 事务。搜索会话有效期 15 分钟，
  每个 token 最多 4 个，进程内总缓存预算 64 MiB；超过预算时回收旧会话。
- 后续分页只提交 `cursor` 和 `limit`；cursor 绑定调用方和 search_id，使用服务端
  签名，不能跨 token 使用。响应返回 `total_matches`、`available_matches`、
  `truncated`、`next_cursor`、`expires_at`。超过 1,000 条时提示缩小年份或子主题。
- 搜索会话内的摘要结果是创建时快照；详情接口返回当前记录及 `content_updated_at`。
  调用方记录读取版本。会话过期、被回收或服务重启返回 410；有效范围设置改变返回
  409，要求重新检索，避免旧缓存继续暴露已禁用来源。返回缓存页之前也检查候选记录
  的当前 is_in_scope；范围已改变则使会话失效。

FTS5 的排序和摘要片段能力可以继续复用，见
[SQLite FTS5 文档](https://www.sqlite.org/fts5.html)。当前规模与机器资源适合先验证
这一方案；是否增加 embedding，应由方向检索的漏召回样例决定。

## 返回给 agent 的证据

搜索默认返回：`paper_id`、标题、年份、来源、作者简表、命中片段、相关性、DOI、
来源链接、`evidence_level`、摘要是否存在、采集/内容更新时间。默认省去收藏状态、
按钮状态和完整机构数组等 UI 字段，完整摘要按需读取。

详情与批量读取再返回完整摘要、作者机构、外部标识和来源说明：

- `metadata_source`、`abstract_source`、`abstract_source_url`；
- `match_method`、`match_confidence`，尤其区分题名近似匹配与 DOI/官方来源；
- `first_seen_at`、`content_updated_at`、`abstract_fetched_at`；
- `paper_external_ids` 中的 DBLP、DOI、官方来源标识；
- `evidence_level: "abstract"`；没有摘要时为 `metadata_only`；
- 固定的 `full_text_available: false`；存在 PDF 链接也不改为 true；
- `abstract_sha256`，基于返回的规范化摘要 UTF-8 文本生成，方便调用方识别内容变化。

详情查询按已有的稳定 paper_id 及索引定位。DBLP 收录前后 dblp_key 可能变化，
agent 书签和研究引用应绑定 paper_id；既有网页详情路由可以继续保留。
摘要和外部来源内容作为资料处理，不应将其中的指令当成工具调用授权。

单篇详情按 ID 返回 404 或 403；批量读取保持请求顺序，逐条标记
`ok` / `not_found` / `out_of_scope`，避免整批失败。稳定 ID 是不透明字符串；
调用方不得根据 dblp_key 自行推导或重建 ID。

## 接入和权限

HTTP API 使用 `Authorization: Bearer <token>`。token 至少含 32 字节随机熵，
服务器只保存 token 标识、SHA-256 校验值、权限和过期时间，支持撤销；
明文只在创建时展示一次。token 文件和明文不进入 Git、日志或调研提示词。

浏览器登录会话保持原用途。`web.py` 的现有 cookie 中间件需要明确分流
`/api/agent/v1/`，交由专门的 Bearer 依赖验证；agent 路由不接受浏览器 cookie 代替 token。
其他 API 仍使用原鉴权，不能让 agent token 获得设置、收藏修改或任务控制权限。
未启用 agent 功能或未配置 token 时，该命名空间返回 404。

每个 token 初始限制为每分钟 60 次请求、其中搜索最多 30 次、同时最多 2 次查询。
单页最多 50 篇、批量读取最多 20 篇、引用导出最多 50 篇；查询最多 512 个字符和
32 个检索词，作者过滤最多 8 项；请求体最多 16 KiB，响应体最多 1 MiB。
结果无法装入响应预算时返回 413 并要求缩小批次，不静默截断摘要。

首期限制 Web 为单进程，使用有锁的内存限流器和搜索缓存。多进程扩容前需要共享
会话与限流存储；不能直接调大 Uvicorn worker 数量后仍承诺跨页结果稳定。
429 返回 Retry-After，数据库忙或不可用返回 503；错误响应统一包含 code、message、
request_id，不向调用方返回 SQL、内部路径或栈信息。

首期新增 API 继续由回环地址 `127.0.0.1:18000` 提供；Nginx 公网 HTTP 80 显式拒绝
`/api/agent/` 和 `/mcp` 路径。代码、网关拒绝规则和 token 配置作为同一次功能发布验证。
开放 HTTPS 时再单独配置这些入口。

个人使用的第一条接入路径可以是 SSH 隧道内的 HTTP API，加本地 stdio MCP 适配。
这样可复用现有 SSH 连接，不必先开放新的公网端口。需要远程 MCP 时再配置 HTTPS，
并按目标客户端支持的协议版本和 MCP 授权规范实现发现、授权及兼容性测试。
普通 HTTP API token 与通用远程 MCP 的 OAuth 接入不是自动等价的。

本地 MCP 使用官方 SDK 处理协议及版本兼容，日志写 stderr，stdout 留给协议消息。
五个工具使用与 OpenAPI 相同的参数和输出模型，声明只读、非破坏性和幂等性提示；
权限由服务端实施，工具注解不作为权限控制。协议行为
依据 [MCP Tools](https://modelcontextprotocol.io/specification/latest/server/tools)，
远程授权依据 [MCP Authorization](https://modelcontextprotocol.io/specification/latest/basic/authorization)。

## 调研流程与后续阶段

1. agent 先读取 status，确认来源、年份、更新时间和缺失数据。
2. 将方向拆成术语、子问题及筛选条件，执行多轮检索，按 paper_id 去重。
3. 批量读取候选摘要；逐篇记录与研究问题的关系、依据和不确定处。
4. 输出论文对照表与综合结论，引用绑定 paper_id、DOI/原始 URL 和读取时间。
5. 摘要未提供的方法细节、实验数值或消融结论标记为“摘要未提供”，并附原文链接供
   用户按需查看；不为此建立全文维护流水线。

第二阶段可增加 `research_runs` / `research_items`，保存用户方向、检索式、候选列表、
纳入/排除理由和已读内容版本，支持重复运行与增量调研。研究状态与原始论文资料分离。

若检索评估显示同义词漏召回，再考虑仅对标题与摘要增加 embedding 或重排。
在出现真实需求前，复用现有 FTS5，控制索引体积与运行成本。

## 具体实现顺序

1. `agent_models.py` / `agent_service.py`：类型化过滤、稳定 ID、精简响应、批量读取、
   纯内存引用格式化。全部 SQL 查询使用 URI `mode=ro` 与 query_only；不调用会迁移
   数据库的初始化或全库导出函数。有效范围配置缺失时返回 503，不能默认为放开全部来源。
2. `agent_auth.py` / `agent_api.py` / `web.py`：token 管理、鉴权分流、限流、缓存、
   五个版本化接口；浏览器侧保持已有契约。引用导出通过新只读函数生成，不直接调用
   现有会初始化 schema 并写文件的 `export_dataset()`。
3. 网关拒绝规则与 SSH 接入：先在现有连接上验证 API，再增加本地 stdio MCP 适配器。
4. 使用真实研究方向评估召回、排序、来源信息和响应长度；之后再决定是否需要远程 HTTPS。

SQLite 当前使用 WAL；只读查询仍需正确处理 WAL/SHM 文件生命周期。保持现有同机数据卷，
通过只读 SQL 连接限制接口；不要把持续更新的库标为 immutable，也不要假设单独把数据库
文件挂载为只读就能正确读取最新写入。依据 [SQLite WAL 说明](https://www.sqlite.org/wal.html)。

预计首期不需要增加论文主表字段；来源、稳定 ID 和内容更新时间已有。
token 与搜索会话独立于论文表，不增加全文存储。

首期验收重点：稳定 ID 在 DBLP 合并后仍可使用；多条件检索正确；agent 凭据不能执行
写接口；返回量和查询成本有界；缺失资料明确标注；每条摘要均有来源；HTTP 与 MCP
调用得到相同结果；用用户提供的几个真实方向评估能否找到已知相关论文。
