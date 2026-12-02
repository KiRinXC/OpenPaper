# OpenPaper 十二个会议来源的收录一致性审计

> 后续口径已变更：2026-12-02 用户明确要求业务库只保留所选会议的正式论文。
> 下文“其他类型保留并筛选”是 12 月 1 日的历史方案，已由后续清理取代。
> 当前规则见 [SSH 接入与收录规则](agent-access-2026-12-01.md)。旧修复清单仅供追溯，
> 不应在清理后的业务库重新应用。

审计日期：2026-12-01。生产库快照时间：北京时间 21:17:08。
范围：配置中的 12 个会议，2020–2026 年。资料限于题录、摘要、官方目录和会议前言/目录，
没有下载论文全文，也没有修改生产论文记录。

## 结论

**当前收录不完全一致。DBLP 同步基本完整，主要问题出在论文归并、内容类型、会议标签与年份口径。**

- 对 84 个“会议 × 年份”组合重新查询当前 DBLP，77,096 条参考记录全部能在库内找到；
  库内另外保留了 1 条当前 DBLP 查询已不再返回的 ICLR 2026 旧记录。
- 独立枚举了 39 个会议年份的官方目录，包含全部 12 个会议的 2026 年目录。
  其余 45 个历史组合完成了 DBLP 对照，没有完成逐篇官方目录独立复核，不能据此宣称
  每一年都与官方网站完全一致。
- 2026 年定位到 **55 组重复/未合并候选**；另有 7 组 ASPLOS DOI 跨 2025、2026 两年重复。
  分组依据包含相同 DOI、同一官方论文页面，以及作者与标题版本对照。候选清单用于逐组复核，
  不能只凭模糊标题分数批量删除。
- 发现 **16 条 USENIX Security 2026 非当年新论文记录、3 条 ASPLOS 2026 keynote、
  122 条在 AAAI 标签下的 IAAI/EAAI 条目**。
- ICML 2025 有 **73 篇官方 Position paper 已入库却被隐藏**，而 2026 年同类内容被纳入可检索范围。

生产库总共 93,623 条，可检索范围内 92,169 条。这个数字包含不同类型的内容，
不能直接解释为“92,169 篇去重后的主会研究论文”。

## 2026 年逐会议结果

表中“库内”指 is_in_scope=1。官方数量按本轮具体目录枚举；有多个轨道或展示事件时明确区分。

| 会议 | 库内记录 | 官方对照口径 | 主要差异 |
| --- | ---: | --- | --- |
| NeurIPS | 9,103 | Poster 网页 9,126 个展示条目，显示标题去重 9,096 个 | 当前页面中的条目均有对应；另有 7 条历史记录当前不再列出。JSON 还含网页没有的 16 个 MLRC 复现赛海报，不能与主会录用论文直接混算 |
| ICML | 6,628 | Poster 目录 6,628 个条目 | 条目集合一致；其中主会 6,341、Position 213、期刊展示 74，当前未清楚区分这些类型 |
| ICLR | 5,359 | 正式论文集 5,351 篇 | 8 组同一论文的重复/未合并记录；包含 1 条已从当前 DBLP 结果消失的旧 key |
| AAAI | 4,863 | 48 分册共 4,920 条，排除 58 条 Journal Track 再版后 4,862；主技术轨只有 4,149 | 多 1 条同 DOI 重复；还混合了其他轨道及 122 条 IAAI/EAAI 内容 |
| S&P | 262 | Accepted Papers 254 篇 | 8 组预收录题名与正式出版题名未合并 |
| CCS | 489 | Accepted Papers 486 篇 | 3 组改名后的旧记录仍保留 |
| USENIX Security | 378 | 官方主席报告确认 362 篇新录用论文 | 多 15 条报告及 1 条 2016 年论文的 Test-of-Time 回顾 |
| NDSS | 265 | Accepted Papers 265 篇 | 当前年份条目集合一致 |
| ISCA | 180 | 官方 program 中 172 篇论文 | 8 组未合并记录；标题格式变化的单篇记录没有误算为漏收 |
| MICRO | 232 | 官方 program 中 223 篇论文 | 9 组不同题名版本或格式变体 |
| HPCA | 133 | 主会 119 + Industry Track 3 = 122 篇 | 11 组未合并记录；3 篇 Industry Track 是有效论文，已排除出重复候选 |
| ASPLOS | 178 | 详细 program 168 个论文条目 | 7 组同年重复候选 + 3 个 keynote；另外有 7 组 DOI 跨年重复 |

ASPLOS 页面概览写 167 unique papers，而详细目录当前实际枚举为 168 个不重复标题。
本审计按详细条目复核，保留这个来源自身的差异，不凭概览数字删除一篇。
NeurIPS 的展示条目数也不是独立论文数：多个展示地点/事件会重复出现同一论文。

官方依据分别为：
[NeurIPS 日程](https://neurips.cc/Conferences/2026/Schedule?type=Poster)、
[ICML 日程](https://icml.cc/Conferences/2026/Schedule?type=Poster)、
[ICLR 论文集](https://proceedings.iclr.cc/paper_files/paper/2026)、
[AAAI 分册目录](https://ojs.aaai.org/index.php/AAAI/issue/archive)、
[S&P 接收目录](https://sp2026.ieee-security.org/accepted-papers.html)、
[CCS 接收目录](https://www.sigsac.org/ccs/CCS2026/program/accepted-papers.html)、
[USENIX 主席报告](https://www.usenix.org/sites/default/files/sec26_message.pdf)、
[NDSS 接收目录](https://www.ndss-symposium.org/ndss2026/accepted-papers/)、
[ISCA program](https://www.iscaconf.org/isca2026/program/)、
[MICRO program](https://www.microarch.org/micro59/program/)、
[HPCA 主会](https://2026.hpca-conf.org/track/hpca-2026-main-conference)与
[Industry Track](https://2026.hpca-conf.org/track/hpca-2026-industry-track)、
[ASPLOS program](https://www.asplos-conference.org/asplos2026/program/index.html)。

## 差异具体在哪里

### 1. 将报告和旧论文回顾当作当年新论文

USENIX Security 2026 的 16 条预收录记录中，15 条是有演讲者介绍的报告，
另一条是 `op_b4fc5703e42d2544440e48b9`：
*Stealing Machine Learning Models via Prediction APIs*。
官方页面明确注明它最初发表于 **USENIX Security 2016**，本次只是回顾。
它在当前库中却被标为 2026 年、可检索、预收录论文。这会误导“近三年论文”检索。
依据：[官方回顾页](https://www.usenix.org/conference/usenixsecurity26/presentation/tot-discussion)。

正式录用数 362 来自主席报告；包含上述内容的节目页有 378 个可解析展示条目。
不能因为节目页数目与数据库一致，就认定研究论文收录正确。
一个报告示例是 [The Six Developers You'll Meet in Security](https://www.usenix.org/conference/usenixsecurity26/presentation/vargas)。

ASPLOS 的 3 条 keynote 也进入了研究论文检索范围；例如
`op_2b397397860e602df3bd53ba` 对应的演讲在官方 program 中明确标为 Keynote 1。
它们具有出版条目/DOI，但不等同于研究论文。
依据：[ASPLOS 官方 program](https://www.asplos-conference.org/asplos2026/program/index.html)。

### 2. 同一论文改名或重新排版后形成两条记录

2026 年候选分布：AAAI 1、ICLR 8、S&P 8、CCS 3、ISCA 8、MICRO 9、HPCA 11、ASPLOS 7。

- AAAI：`op_45a61a0a2455a90d35e74772` 和 `op_7ebeb998f0eea9b179b40c0a`
  对应同一个 DOI `10.1609/aaai.v40i17.38516`，题名中的 `wth` 与 `with` 形成两条记录。
- HPCA：`op_f0341a6fb552decc6bf6cebb` 和 `op_796dc3072beb602a1441a47f`
  对应同一个 DOI `10.1109/hpca68181.2026.11408505`，题名存在 Architectural/Architecture 变体。
- CCS：旧名 Pluto 与当前官方名 Mior 的作者一致，在库内分成两个 paper_id。
  完整标题、作者复核结果及记录 ID 均保留在证据文件中。

同 DOI 或同官方论文页面是较强的归并证据；作者与标题版本相符的候选仍建议逐组复核后合并。
模糊匹配只是寻找候选。例如历史 ICLR 2025 的 TSVD，单看题名最近邻会误配到另一篇论文；
核对作者后才确定它与 LoRanPAC 对应。

### 3. AAAI 会议标签与轨道口径混合

AAAI 2026 的主技术轨 1–43 共 4,149 条。当前 4,863 条还包括：

| 类别 | 当前范围内条目 |
| --- | ---: |
| AI Alignment 专题 | 106 |
| AI for Social Impact 专题 | 162 |
| Senior Member Presentation | 19 |
| New Faculty Highlights | 29 |
| Emerging Trends | 10 |
| Doctoral Consortium | 40 |
| Student Abstract / Poster | 132 |
| Undergraduate Consortium | 22 |
| Demonstrations | 71 |
| IAAI 独立会议内容 | 74 |
| EAAI 独立会议内容 | 48 |
| 同 DOI 重复额外行 | 1 |

以上不是都应删除的无效内容，但应明确类型；IAAI/EAAI 不能无区别地标成 AAAI 主会论文。
目前 58 条 Journal Track 再版记录被正确排除在可检索范围之外。
依据：[第 47 分册](https://ojs.aaai.org/index.php/AAAI/issue/view/729)、
[第 48 分册](https://ojs.aaai.org/index.php/AAAI/issue/view/732)。

### 4. 同类论文在不同年份被不同方式过滤

ICML 2025 的 PMLR 正式卷列出 3,330 篇，其中 73 篇 Position paper 在库内已经存在，
但 `is_in_scope=0`、`scope_reason=associated_proceedings`，当前搜索只显示 3,257 篇。
2026 的收录却包含 213 篇 Position paper，另外还有 74 个期刊论文展示条目。
这不是采集漏掉 73 篇，而是可见范围的规则不一致。
依据：[ICML 2025 正式卷](https://proceedings.mlr.press/v267/)、
[ICML 2026 官方节目数据](https://icml.cc/static/virtual/data/icml-2026-orals-posters.json)。

NeurIPS 同样混合主会、数据集、Position、期刊展示等来源。
其 2021 年主会 2,334 篇与 Datasets/Benchmarks 174 篇合计 2,508，不能只拿主会页面
2,334 与库里的总数比较。2026 的官方 JSON 还有 16 个 MLRC 复现赛海报，
当前采集的 Poster 网页没有这些条目，是否应纳入取决于预定轨道范围。
依据：[2021 数据集论文集](https://datasets-benchmarks-proceedings.neurips.cc/paper/2021)、
[2026 官方节目 JSON](https://neurips.cc/static/virtual/data/neurips-2026-orals-posters.json)。

### 5. 发表年份、展示年份和来源中消失的记录

- ASPLOS 有 7 组相同 DOI 同时出现在 2025、2026 年。
  例如 `10.1145/3676642.3736121` 在出版元数据中归属 ASPLOS '25，
  同时又出现在 2026 官方 program。应区分 publication_year 与 presentation/event_year，
  不应让同一个 DOI 在调研候选中变成两篇独立论文。
  依据：[DOI 出版条目](https://doi.org/10.1145/3676642.3736121)、
  [2026 program](https://www.asplos-conference.org/asplos2026/program/index.html)。
- NDSS 2021 接收页的 90 个条目中，有 3 个标题在库内归于 2020。
  这是年份/展示安排差异，不是数据库里根本没有这 3 篇。
- 找到 14 条历史记录未出现在本轮对应的当前官方目录中，分布于 NeurIPS、ICML、ICLR、
  USENIX Security、NDSS。部分旧详情 URL 返回 404，部分要求登录。
  **这些现象不能单独证明撤稿**，应标记待核验，保留来源历史。
- ICLR 2026 旧 DBLP key `conf/iclr/ChenWHZDZ26` 当前不再返回，
  而 `conf/iclr/ChenWHZDZ26a` 仍在；库内两条均保留。

## 原因与建议修改顺序

代码与数据表明有三类机制需要完善：

1. **内容类型识别。** 官方 program 中的报告也有标题、摘要和作者区域；当前部分解析器
   直接把展示条目当作论文。DBLP 主目录中的 keynote 又可能没有“Keynote:”题名前缀，
   仅靠标题黑名单不足。应保存来源标注的 research / position / journal-presentation /
   invited-talk / keynote / award-discussion 等类型，并为研究检索设置明确的默认范围。
2. **身份归并。** `publications.py::_identity_candidates` 主要依赖来源 ID、DOI 和规范化后
   完全相同的标题。标题改动、公式/Unicode 差异、DOI 后补与跨年展示会留下多条记录。
   应优先使用稳定外部标识和 DOI；对标题+作者候选建立待复核合并记录，保留旧 ID 别名。
3. **来源生命周期。** 当前同步主要执行插入和更新，没有完整处理“来源不再列出该条目”。
   应保存每次来源快照和 last_seen，区分未公开、暂时获取失败、改名、撤回、迁移；
   不以单次网络失败触发删除。

优先处理明确的分类错误与同标识重复，再统一 Position、期刊展示、学生摘要等保留策略，
随后处理跨年展示和来源状态。没有必要为这些修复维护论文全文。

摘要覆盖是另一项指标：当前范围内仍有 220 条缺失摘要，其中 MICRO 2026 占 169 条；
题录已经存在不代表 agent 可以读到摘要。

## 可复核证据与限制

- [84 个会议年份对照表](audits/2026-12-01/coverage-by-venue-year.csv)
- [55 组重复候选及 paper_id](audits/2026-12-01/duplicate-candidates.csv)
- [分类、年份、隐藏记录和来源状态问题](audits/2026-12-01/classification-issues.csv)
- [请求来源、时间、HTTP 状态及响应 SHA-256](audits/2026-12-01/sources.csv)
- [审计统计 JSON](audits/2026-12-01/summary.json)

DBLP 使用其公开 SPARQL 服务重新获取，不使用项目缓存；另外检查了这些会议在相关年份
是否存在缺少 yearOfEvent 而被项目查询遗漏的记录，结果为 0。
DBLP 说明该服务每日同步其维护的数据：[服务说明](https://sparql.dblp.org/)。

逐条比对先使用标识/DOI/论文页面，再用标题规范化与作者复核；没有把标题相似度本身当作
可以删除记录的充分证据。官方目录中的重复展示、报告、跨年重列都单独处理。
部分历史 S&P 页面存在 TLS/404/版式问题、ICLR 2023 不在当前 proceedings 站点，
这些组合没有被记为“官方 0 篇”。

原始生产题录快照、官方响应缓存、比较程序及中间结果保存在本地
`data/audits/20261201-coverage/`；生产题录快照也保留在服务器
`/home/ubuntu/OpenPaper-maintenance/20261201/coverage-audit/`。以上为审计阶段结论，
当时未合并或删除论文；后续修复结果记录如下。

## 分类与归并修复

用户确认的默认范围为研究论文和 Position。其他学术材料保留，用类型筛选查看。
IAAI/EAAI 按实际会议归属保留，可在“全部学术类型（含同场会议）”中查询。

修复清单包括 USENIX 15 个邀请报告、1 个 2016 年论文回顾、ASPLOS 3 个 keynote，
以及从 AAAI 分离的 IAAI 74 篇、EAAI 48 篇。归并 55 组同年重复和 7 组 ASPLOS
跨年重复。每组先核对 DOI、论文链接或作者，再执行有备份的事务归并。
每个旧 ID、旧 DBLP key 均保留别名；关联的摘要、来源、收藏和作者单位有迁移或
完整归档。另有 1 篇保留记录从重复项补回了原本缺失的摘要。

副本验证后总记录数为 **93,561**，原为 **93,623**；18 条收藏全部保留。
默认研究论文与 Position 合计 **90,878**。类型分类另外保留了 800 条学生摘要、
245 条期刊展示／再版等记录。NeurIPS “bridging the future”中 6 条没有足够论文
类型依据的独立记录放入“类型待核验”，未将其推定为研究论文。

| 2026 来源 | 默认检索数量（研究论文＋Position） |
| --- | ---: |
| NeurIPS | 9,010 |
| ICML | 6,554（研究 6,341＋Position 213） |
| ICLR | 5,351 |
| AAAI | 4,417 |
| S&P | 254 |
| CCS | 486 |
| USENIX Security | 362 |
| NDSS | 265 |
| ISCA | 172 |
| MICRO | 223 |
| HPCA | 122 |
| ASPLOS | 收录年 161；展示年 168 |

年份规则：`papers.year` 保留题录归属年，`bibliographic_year` 只填有证据的发表年，
`paper_presentations` 单独保存会议展示年。期刊展示不再把会议年当作期刊发表年。
同一篇跨年展示论文只保留一个 `paper_id`，按展示年筛选时仍能找到它。

代码修复涉及：官方 submission group／OJS section／USENIX 节点类型解析；
稳定论文链接匹配、疑似标题版本进入待核验队列；旧 ID 重放保护；已核实分类的
优先级；预收录无 DBLP 目录时的范围保护；历史 Position 类型保留；作者未变但
日程页没有单位时保留已有单位；移除逐篇单位更新中的全表初始化和隐式提交。
源记录消失或返回 404 不触发自动删除。

验证包含 Windows 和生产 Python 3.12 环境的 **183 项测试**、前端 TypeScript/Vite
构建、SQLite 完整性、外键和关联记录、外部内容 FTS 索引、62 个旧 ID 的接口访问、
分类筛选、登录保护和 ASPLOS 跨年检索。2026-12-01 23:05（北京时间）完成上线；
全量重放的 77,096 条 DBLP 元数据及 28,090 条官网展示记录未造成重复重新插入，
分类、会议归属和范围变化为 0。正式环境的 Web、worker 与网关均已验证正常。

- [62 组归并清单](audits/2026-12-01/repair-merges.csv)
- [修复后的会议／年份／类型统计](audits/2026-12-01/catalog-after-repair.csv)
- [测试、重放与上线验证结果](audits/2026-12-01/repair-verification.json)
- [带来源证据的修复清单（gzip JSON）](audits/2026-12-01/catalog-repair.json.gz)
- `scripts/build_catalog_repair.py` 从留存审计证据生成清单，不访问生产库。
- `python -m openpaper.catalog_repair DB MANIFEST --output-db NEW_DB --report REPORT`
  默认在新副本演练；实际应用需要 `--apply --backup NEW_BACKUP --report REPORT`。
- `scripts/replay_catalog_audit.py` 用离线来源缓存重放；仅用于可丢弃的验证副本。

仍保留此前 14 条来源状态不明的记录供后续核验；本次不把它们标成撤稿。
MICRO 2026 去重后的 160 条缺失摘要仍是独立的补充任务，本次未下载或维护论文全文。
