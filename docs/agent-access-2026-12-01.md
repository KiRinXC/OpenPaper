# OpenPaper agent 开放与接入方法

更新：2026-12-02。范围：所选会议正式论文的题录与摘要。

## 当前首选：已有 agent 直接 SSH 查询

用户选择先使用已有 SSH 权限，由 agent 直接登录 `tencent` 查询。当前 agent 已具备
这种能力，无需用户配置隧道、HTTP token 或 MCP。下文隧道和接口接入材料保留为备选。

生产库位于运行容器内 `/app/data/papers/openpaper.sqlite3`，对应 Docker 卷
`openpaper_openpaper-data`；项目目录的数据库是初始化副本。
agent 可以通过 `sudo -n docker compose exec -T web python ...` 使用当前生产版本的
`openpaper.search` 只读函数，或用 SQLite URI `mode=ro` 执行自定义 SELECT。
首次查询先确认来源和年份覆盖，再检索候选、分批读取摘要、附来源进行调研。
不为调研下载或维护论文全文。

### 分类、身份与年份的统一口径

按用户最新要求，业务库只收录所选会议的主会研究论文和正式 Position 论文。
邀请报告、keynote、摘要、期刊展示、demo 说明、附属活动、同场但未选定的其他会议
不再作为论文保存在业务库中。正式论文以 oral 或 poster 展示不影响收录。
界面仅提供关键词／作者、会议和年份；没有类型或年份口径下拉框。
结果可按相关度、年份从新到旧、年份从旧到新或最近内容更新排序。
`search_papers(..., sort='auto')` 对关键词检索默认按相关度，对浏览／作者检索
默认按年份从新到旧；还可显式传入 `relevance`、`year_desc`、`year_asc`、
`updated`。没有可检索关键词时 `relevance` 回退到 `year_desc`。
会议筛选不再隐式置顶今日更新；日期提示只用于标记，`updated` 由用户主动选择。
旧 `content_type='all'` 与默认范围相同，不再开放其他学术活动条目。

“预收录”是题录核验的过渡标记：论文已经获会议官方录用，但尚未匹配正式 DBLP
题录。匹配后 `publication_status` 从 `provisional` 转为 `published`，标记自动消失。
正常论文不显示“已收录”或“已录用”常驻标签；该状态不等于摘要是否已补齐。

SSH 登录后，在 `/home/ubuntu/OpenPaper` 运行：

```sh
sudo -n docker compose exec -T web python - <<'PY'
import json
from pathlib import Path
from openpaper.search import search_papers
db = Path('/app/data/papers/openpaper.sqlite3')
result = search_papers(db, query='network measurement', page_size=10)
print(json.dumps(result, ensure_ascii=False))
PY
```

`year` 是题录归属年；返回的 `publication_year` 来自单独的 `bibliographic_year`
字段，只在有出版证据时填写。
直接查 SQLite 时也应使用 `bibliographic_year`；旧的 `papers.publication_year`
因兼容已有收录流程而保留，不作为已核实的发表年份使用。
`presentations` 保存同一论文的会议展示信息，`year_basis='presentation'` 可按展示年
查找；例如 ASPLOS 2026 的 7 篇往年论文会返回原有论文 ID，不另造一篇新论文。

SQL 调研使用 `paper_id` 去重；旧 `paper_id` 或 DBLP key 先查 `paper_id_aliases`，
或直接调用 `get_paper(db, old_id)`。`paper_classifications` 保存已核实的分类及来源，
`paper_merge_history` 保存真实论文每组归并前的记录和关联数据。
`ingestion_exclusions` 仅保存被拦截的来源标识、原因及证据链接，不存题名、摘要或作者。
清出的旧条目及关联数据在独立备份中留档，不参与业务查询；后续同步发现的同类误收录
也会先存到库文件旁的 `excluded-records/`，再从业务表移除。
标题相似但身份未确认的新增论文候选进入
`metadata_merge_reviews`，应先核对来源再决定归并。

## 现在可用与待实现的部分

| 项目 | 状态 |
| --- | --- |
| `ssh tencent` | 已验证可连接 |
| 服务器 `127.0.0.1:18000` 的 Web/API | 正常运行；业务接口需要现有网页登录会话 |
| 本地 `127.0.0.1:18180` → 服务器 `127.0.0.1:18000` | 本轮已通过临时 SSH 隧道验证；测试结束后已关闭 |
| `/api/agent/v1/*`、独立只读 token | 设计阶段，尚未实现 |
| 本地 stdio MCP 适配器 | 设计阶段，尚未实现 |
| 公网 HTTPS / 远程 MCP | 尚未配置；需要域名/TLS，远程 MCP 还需适配客户端授权 |

下面只有第一节的 SSH 和健康检查命令现在即可使用。后续 agent API 命令和 MCP 配置
是实现后的接入模板，不能把当前网页返回的 HTML 当成接口成功响应。

## 1. 个人电脑使用：优先通过 SSH

Windows PowerShell 中启动隧道，保持这个窗口运行：

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L 127.0.0.1:18180:127.0.0.1:18000 tencent
```

本地 18180 只监听回环地址，远端连接已有的 18000；服务器无需新增入站端口。
另开 PowerShell 验证已有服务：

```powershell
Invoke-RestMethod http://127.0.0.1:18180/api/health
```

预期返回 `status: ok`。本轮实测健康检查为 200，未登录的 `/api/search` 为 401，
说明网络通路有效且登录保护仍生效。用 Ctrl+C 结束 SSH 会话即可关闭隧道。
如果 18180 被占用，选用另一个本地端口，并同步修改后续 base URL。

隧道能访问现有网页，但现有浏览器登录尚不是独立 agent 凭据。
首次 agent 功能发布时再生成只读 token；不需要将网页管理员密码放进 agent 的提示词。

## 2. 自研 agent / 脚本：HTTP API 模板

本节需先完成 agent API 实现、配置只读 token，并打开第一节的隧道。

Base URL：`http://127.0.0.1:18180/api/agent/v1`。
鉴权：每次请求携带 `Authorization: Bearer <token>`；无需网页登录 cookie。

PowerShell 示例，通过隐藏输入获取 token，不将明文写入命令历史：

```powershell
$openpaperBase = 'http://127.0.0.1:18180/api/agent/v1'
$openpaperSecret = Read-Host '输入 OpenPaper 只读 token' -AsSecureString
$openpaperToken = [System.Net.NetworkCredential]::new('', $openpaperSecret).Password
$openpaperHeaders = @{ Authorization = "Bearer $openpaperToken" }

$library = Invoke-RestMethod "$openpaperBase/status" -Headers $openpaperHeaders

$query = @{
    query = 'network measurement'
    query_mode = 'all'
    filters = @{
        year_from = 2023
        year_to = 2026
        venues = @('USENIX Security', 'CCS')
        has_abstract = $true
    }
    sort = 'relevance'
    limit = 10
} | ConvertTo-Json -Depth 6

$results = Invoke-RestMethod "$openpaperBase/search" `
    -Method Post -Headers $openpaperHeaders `
    -ContentType 'application/json' -Body $query

$ids = @($results.items | Select-Object -First 5 | ForEach-Object { $_.paper_id })
if ($ids.Count -gt 0) {
    $batch = @{ paper_ids = $ids } | ConvertTo-Json
    $papers = Invoke-RestMethod "$openpaperBase/papers/batch" `
        -Method Post -Headers $openpaperHeaders `
        -ContentType 'application/json' -Body $batch
}
```

翻页时使用返回的 cursor，避免重发并修改查询：

```powershell
if ($results.next_cursor) {
    $page = @{ cursor = $results.next_cursor; limit = 10 } | ConvertTo-Json
    $next = Invoke-RestMethod "$openpaperBase/search" `
        -Method Post -Headers $openpaperHeaders `
        -ContentType 'application/json' -Body $page
}
```

引用导出模板：

```powershell
if ($ids.Count -gt 0) {
    $request = @{ paper_ids = $ids; format = 'bibtex' } | ConvertTo-Json
    $citations = Invoke-RestMethod "$openpaperBase/citations" `
        -Method Post -Headers $openpaperHeaders `
        -ContentType 'application/json' -Body $request
}
```

所有输出均为 JSON；引用文本位于返回结果对应条目的 `citation`，缺失论文逐条标注。
默认搜索只返回短片段，批量读取返回完整摘要。服务不会自动下载论文全文。

## 3. 支持本地工具进程的 agent：stdio MCP 模板

调用路径为：agent → 本地 MCP 进程 → SSH 隧道 → HTTP API。
本地进程不需要复制整个数据库。MCP 适配器需要作为后续实现的一部分提供，
使用官方 SDK，通过 HTTP 调用上述五个只读工具。

下面是常见客户端配置结构示例；具体导入位置由客户端决定。路径和脚本在实现后填写，
`openpaper_mcp.py` 目前尚不存在：

```json
{
  "mcpServers": {
    "openpaper": {
      "command": "C:\\path\\to\\venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\openpaper\\scripts\\openpaper_mcp.py"],
      "env": {
        "OPENPAPER_API_BASE_URL": "http://127.0.0.1:18180/api/agent/v1",
        "OPENPAPER_AGENT_TOKEN_FILE": "C:\\path\\to\\private\\openpaper-token.txt"
      }
    }
  }
}
```

token 文件只在调用方受保护的位置保存，不进入源码目录。适配器读取环境变量和文件，
连接隧道，向客户端公布 `get_library_status`、`search_papers`、`get_paper`、
`get_papers`、`export_citations`。

MCP 的 stdio 方式由客户端启动本地子进程，适合这种接入结构；协议使用 SDK，
不手写依赖某一协议版本的 JSON-RPC 握手。参见
[MCP transports](https://modelcontextprotocol.io/specification/latest/basic/transports)。

只接受远程 URL 的云端 agent 无法使用你电脑上的 localhost 地址，需要下一节的方式。

## 4. 需要远程访问时：HTTPS 与远程 MCP

独立开放需要按以下顺序实施：

1. 为用户控制的域名配置 DNS 与 TLS 证书，在网关增加 HTTPS；云安全组仅按需开放 443，
   后端 18000 继续绑定回环地址。
2. 自研程序通过 `https://<你的域名>/api/agent/v1` 加只读 Bearer token 访问。
   HTTP 80 不接收 agent token；说明书和客户端必须直接使用 HTTPS URL。
3. 远程 MCP 增加 `https://<你的域名>/mcp`，使用目标客户端支持的 Streamable HTTP，
   同时实现相应授权和发现流程。普通 REST API 与 MCP 协议入口是两个地址。
4. 若接入通用远程 MCP 客户端，按 MCP 授权规范实现 OAuth、资源元数据和授权服务器
   发现；不能假设任意客户端都支持填写自定义静态 token。

当前未配置域名和 HTTPS，这一节是开放步骤。个人桌面接入可以先完成前面的 SSH + stdio。
远程认证细节依据 [MCP Authorization](https://modelcontextprotocol.io/specification/latest/basic/authorization)。

## 5. 使用约定和上线检查

agent 首次调用 status，确认库的来源和年份；检索后按稳定 ID 去重，再分批阅读摘要。
调研报告必须注明依据为摘要。摘要没有给出的实验细节标记为“未提供”，附来源链接。

上线检查应包括：

- token 缺失、撤销、过期均不能访问；只读 token 不能修改设置或触发采集。
- 相同 token 能完成 status → search → batch → citations；MCP 与 HTTP 结果一致。
- 搜索分页跨请求保持本次会话排序，缓存过期返回 410，范围变更返回 409。
- 批量缺失 ID 不导致整批失败；没有摘要时明确返回 metadata_only。
- 401 为鉴权问题；403 为范围/权限问题；413 提示缩小批次；422 为参数错误；
  429 按 Retry-After 重试；503 为服务暂不可用。不能把这些情况解释为“没有论文”。
- HTTP 网关拒绝 agent 路径，SSH 通路可用；后续开放 HTTPS 时单独验证证书与鉴权。
- 不增加 PDF 或全文内容存储；检索摘要、引用导出不触发后台全文下载。
