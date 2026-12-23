# AGENTS.md

给在这个仓库里工作的 coding agent（包括 Orbit 自己和 Claude Code）的说明。

产品名是 **Orbit**（D72）：界面、人设、命令（`orbit`）、README 用这个名字；仓库、Python 包 `myagent`（含 `myagent.pa`）、环境变量前缀 `PA_*`、`PA_HOME`、默认知识库目录“MyAgent 知识库”这些数据层的名字不改，改了老用户的数据和配置就找不到了。

## 环境

- Windows 10，shell 是 PowerShell；Python 3.11+（conda）。命令用 PowerShell 语法，路径注意反斜杠和中文。
- 核心依赖：`openai numpy python-dotenv jieba lark-oapi tzdata mcp pytest`（清单见 `requirements.txt`；`mcp` 只在差旅 agent 连 12306 时用，测试不需要）。第二阶段优先使用标准库（`imaplib`、`email`、`tomllib`、`xml.etree.ElementTree`、`urllib`），按需引入 `feedparser` / `icalendar` / `inspect-ai`。`tzdata` 是 Windows 上 `zoneinfo` 解析 `Asia/Shanghai` 的前提。
- 密钥与本地敏感配置只放在 `.env`（`LLM_* / BG_LLM_* / QUARANTINE_LLM_* / EMB_* / FEISHU_* / PA_* / PA_BLOCKED_KEYWORDS / MAIL_* / CAL_*`），不要读取、打印或提交 `.env`。**绝不接入实习公司的任何账号、邮箱、日历、文档或代码数据。**

## 结构

- 内核（已就位）：`myagent/`（`__main__.py cli.py agent.py llm.py tools.py progress.py prompt.py session.py compaction.py`）。
- Personal 第一阶段（已就位）：`myagent/personal/`（`gateway.py config.py clock.py prompts.py approval.py scheduler.py subagent.py ptools.py inspector.py profile.py review_filter.py telemetry.py`、`channels/`（`feishu.py`、`local.py` 本机渠道，D55）、`memory/` 含 `write_filter.py` 与 `dream.py`）。
- Personal 第二阶段（W2–W6 新增）：
  - `myagent/personal/daily/`（`sources/` · `quarantine.py` · `rank.py` · `planner.py` · `brief.py` · `checkin.py`；D63 起论文来自顶会论文池 `venue_pool.py` + `sources/venues.py`（各会议官网解析器，HTML 页校验年份；只读访问、每周刷新一次），arXiv 每日抓取默认关闭、只用来按标题补摘要。官网改版时修对应解析器并更新 `tests/test_venues.py` 的页面片段；不要为了拿数据去绕反爬验证）
  - `myagent/personal/vault/`（`index.py` · `spots.py` · `mastery.py` · `questions.py` · `playbooks.py` · `moc.py` · `graphcolor.py`；W4 起由 `vault/spots` 替换 `memory/graph.py`）
  - `myagent/personal/skills.py`（`SKILL.md` 加载、`skill_load` 工具、执行期工具白名单）
- Personal 第三阶段（2026-12-07 目标对齐，D37–D52，按剩余排期 R1–R4 新增；R1–R4 已完成）：
  - ✅ `memory/scope.py`（D79，原来的 `space.py` 和 `/space` 已删）：每条记忆的分类 `space ∈ {study, life, global}`，差旅算 life。没有“当前空间”。分类由抽取那次模型调用顺便标（`label_of`，认不出算 global），用了 `TOOL_SPACE` 里工具的那一轮由代码定；召回走 `Retriever.recall`（`lead_of` 判主次、`quota` 分名额），后台检索和 `memory_search` 走 `Retriever.search`（`spaces=None` = 两边都查）。新增只属于一边的工具时加进 `TOOL_SPACE`。代码里叫 `space`，不叫 workspace，以免和 `PA_WORKSPACES`（coding sub-agent 的工作区白名单）混淆。
  - ✅ `myagent/personal/reminders.py`（D56）：`ReminderBook` 把调度器和 `reminder_log` 绑在一起，用户任务的增删都走它；`reminder_add`（原样发送，不调模型）与 `cron_add`（agent 跑 prompt）是两类；`/remind`。
  - ✅ `myagent/personal/actions.py`（D57 命令即工具）：可由自然语言触发的操作写成 `Action`（工具名、描述、参数、run、所属斜杠命令和 parse），斜杠命令和模型工具都从它生成。**新增这类操作时写 Action，不要再单独写命令分支或工具**；可撤销的写操作标 `auto=True` 并加进 `autonomy.AUTO_WRITES`（`tests/test_actions.py` 会核对）。自然语言命中率用 `python -m eval.nl_intents`（真实模型，约 30 次调用）。
  - ✅ `myagent/personal/tasks.py`：轻量任务账本（`tasks` 表 + `task_view` 视图），TTL 到期在晚间询问，不自动删除；`/task`。
  - `myagent/personal/life/`：✅ `ledger.py`（手动记账、`ledger_rules.toml` 规则分类（中文键要加引号）、月度汇总、预算；`ledger_add` 那一轮不做 facts 抽取）、✅ `trips.py`（D38 / D54：只做行程规划；日历标题不进模型 prompt；解析日期 / 地点 / 出发地 / 预算、ICS 冲突检查、预览与确认、出发提醒；草稿存 `PA_HOME/trips/`，不写 Vault）、✅ `travel.py` + `travel_sources.py`（D58 差旅 agent：代码查 12306 / Open-Meteo / OSM，agent 出 JSON 行程，代码校验后渲染；主 agent 只有 `travel_plan / travel_revise`，只出预览，确认由用户做；差旅会话每个行程一份 `PA_HOME/trips/<plan_id>.jsonl`；酒店没有实时房价源，房价由代码按档次给参考区间（`PA_HOME/travel.toml`），实时房价走预留的 `HotelPrices` 适配器，不接 Bright Data 这类绕反爬的抓取）。
  - ✅ `myagent/personal/mcp_client.py`（D58）：通用 MCP 客户端，只做只读查询。服务配置在 `PA_HOME/mcp.toml`（默认只有 12306 的查询类工具）；子进程在空目录 `PA_HOME/mcp_cwd/` 里启动、只继承最小环境变量（mcp-server-12306 会读 cwd 下的 `.env`）。新增数据源时：结果在适配器里裁成固定字段并限长、拿不到抛 `SourceError` 写成“未查询”，不要让模型编；测试注入假的 opener / fetch，不联网。
  - ✅ `myagent/personal/autonomy.py`：三档自主权（自动 / 确认 / 只读建议）与 `/autonomy`；`PA_HOME/autonomy.toml` 只能把单个工具调严。审批策略一律经 `gateway._policy(mode)` 取，不要再直接用 `approval.main_policy` 之类的内置策略。
  - 🚧 `myagent/personal/settings.py`（D70 大众化一期 P1a）：所有用户可调配置的字段表（`FIELDS`，默认值的唯一来源，`Config.from_env` 也从这里取）、`load_env`（进程环境 > 仓库 `.env` > `PA_HOME/.env`）、`Settings` 读写 `PA_HOME/.env`（整体校验、原地改、密钥只露末四位）和五个 TOML（白名单文件名、写前 tomllib 校验、留 `.bak`）；本机渠道 `settings_*` / `config_file_*` 消息。缺模型配置时网关以设置模式启动（`Unconfigured` 占位模型，对话回“先完成向导”，不跑定时任务）。新增用户可调的环境变量时先加进 `FIELDS`。
  - 🚧 `myagent/personal/modules.py` + `onboarding.py`（D70 P1a）：功能模块开关 `PA_MODULES`（学习 / 论文 / 记账 / 差旅 / 邮件 / 日历，默认全开；没开的模块工具不注册、命令回提示、早报不取，邮件和日历在 `Config.from_env` 一处关掉）。新增属于某个模块的工具或命令时，记得加进 `MODULE_TOOLS` / `MODULE_COMMANDS`（`tests/test_onboarding.py` 核对名字真实存在）。首启向导后端走本机渠道 `wizard_*` 消息：厂商预设（只写接口地址和向量模型名，对话模型从 /models 选）、测通（只在用户点测试时请求）、保存模型配置（没有向量模型的厂商要另配一家）、模块、画像（复用 `profile.draft_from_answers`，只拼原话）、论文关键词（只在 sources.toml 不存在时写）、完成标记。
  - 🚧 `vault/kb.py` + `pairing.py`（D70 P1b）：`PA_VAULT` 默认是“文档/MyAgent 知识库”，学习目录没设置时只读知识库；网关启动时 `ensure_knowledge_base` 只建 Spots / Papers / Playbooks / MOC（已有 Vault 不碰原内容）；`kb_overview / kb_spot / kb_graph` 只读。飞书配对码：桌面端 `wizard_feishu_pair` 拿码，飞书单聊发给机器人后由网关核对并写 `FEISHU_OWNER_OPEN_ID`；配对窗口外的 6 位数字照常处理。`delegate_coding` 是开发者选项：`PA_WORKSPACES` 为空就不注册；需要它的评测（R5 注入、自然语言命中率）在临时网关里显式配工作区。
  - ✅ `myagent/personal/config_actions.py` + `suggest.py`（D70 P1c / D71 ⑨）：自然语言改配置只走 `config_set`（白名单 `settings.CHAT_SETTABLE`；不用重启的键直接执行、回复后发 `config_undo` 撤销卡片，要重启的键审批，档位在 `autonomy.builtin_level` 按 `is_auto_key` 判定；`settings.LIVE` 里的字段由 `gateway.apply_settings` 立即生效）；全局权限模式（标准 / 每步都问 / 只读，kv `permission_mode`）只能由用户经 `/autonomy mode` 或桌面端切换，不要给模型加切换它的工具；新增可在对话里改的配置时同时加进白名单和 `ALIASES`。顺带建议的时机、配额、冷却都由代码定（`suggest.pick`），接受按钮只能跑 `ALLOWED_PREFIXES` 里的命令，不要让模型决定发不发建议。
  - ✅ `desktop/`（D70 P1c 壳，D71 界面改版，D72 改名 Orbit：方形图标 `assets/orbit-icon.png`（设计稿原图；窗口图标是 `icon.png`，侧栏 / 向导 / 欢迎页用 D78 抠出的 `orbit-mark*.png`）、圆形头像 `assets/orbit-avatar.png`（主区顶部 / 空白对话页），都从用户的设计稿裁出，不要再画 SVG 替代；首次见面开场白由网关 `onboarding.greet_once` 写进主会话，不要在前端另画）：`main.js` 主进程连本机渠道（hello `client: desktop`，和 TUI 一样收主动消息）、必要时 `python -m myagent.pa start/stop`，页面经 `app://local/` 自定义协议加载（只映射 `renderer/`）；`preload.js` 只暴露 `gw.send / connect / restart / setTheme / onMessage / onStatus`；`renderer/js/` 是无构建的 ES modules（`chat / sidebar / tasks / goals / kb / settings / wizard / markdown / dom / gw / modal`），CSP 只允许本地脚本和样式，网关文本一律 `textContent` 或 `markdown.js`（自写解析器，只用 DOM API 建节点，链接不可点）；`npm test`（在 `desktop/`）跑 `markdown.js` 和 `profile-scene.js` 的离线测试。新的协议消息：`history / history_sessions`（`personal/history.py`，只读会话日志；`history_sessions` 给起止时间 `ts / end_ts`，只有主动消息的会话 `title` 为空、带 `sources`，侧栏按天分组；一条历史会话 = 一个主会话文件，切分规则在 `gateway.needs_reset`）、`tasks_overview / tasks_update / tasks_cancel_reminder / permission_set / home`、广播 `relay`（飞书对话转给桌面端）。开发时 `set MYAGENT_PYTHON=<General 的 python.exe>`、`cd desktop && npm install && npm start`。冒烟测试用临时 `PA_HOME` / `PA_VAULT` 加 `PA_DEV_ENV=0`（跳过仓库 `.env`，不让真实密钥和飞书凭证混进临时网关，否则会和真网关抢飞书长连接）。
  - ✅ `myagent/personal/selfdoc.py`（D69）：system prompt 里固定的 `<about_myself>` 自我说明 + 只读工具 `self_docs`（检索 DESIGN.md / AGENTS.md）。改了渠道、审批、记忆、文件边界这类架构，要同步改 `OVERVIEW`（`tests/test_selfdoc.py` 会核对）。
  - ✅ `myagent/personal/metrics.py`：指标计算（只接 sqlite 连接、只做 SELECT），`/inspect` 指标页，每周快照写到 `PA_HOME/metrics/`；`eval/metrics.py` 是只读命令行入口。
  - ✅ `myagent/personal/memory/export.py`（`/memory export`）；`telemetry.attach_usage_recorder`（内核 `llm.on_usage` 回调 → `llm_usage` 表）与 `/trace replay`。
- 学习助理（2026-12-12，D66–D68，借鉴 Inno Agent learner-state-v2 RFC）：
  - ✅ `vault/prereqs.py`（D66 先修边）：确认过的先修只写在 spot frontmatter `requires: ["[[X]]"]`，`scan_vault` 全量重建 `prereqs` 表（curated）；模型推断的边只以 `model_inferred / proposed` 存库，用户确认路径后才写进 agent 拥有的 spot。wikilink 仍只表示“相关”，不要拿它当先修。
  - ✅ `vault/paths.py`（D66 学习路径，D77 修订）：`/路径` 与 `learn_path`（只出预览）；确认后存 `tasks(kind='path')`，进度读取时现算（达标 = level ≥ 2、R > 0.7、没有 active / repairing 误解），不要把进度写回库。D77：步骤是模型按学习顺序列的“要学的内容”，不限于库里已有的；期限只由代码 `parse_deadline` 从用户原话里认（`learn_path` 的 goal 要照抄原话），说了期限的卡片确认时经 `gateway._commit_path` 一并建学习目标；排不出步骤就报错，不存空路径。“学几天”和“哪天学完”分开（`parse_schedule`）：说了不是今天学就只定步数、不设期限；同一主题的新预览作废旧预览，确认时替换旧路径（`_same_topic`），不要让同主题的两张卡都能点。
  - ✅ `vault/placeholders.py`（D77 占位知识点）：路径里还没有笔记的步骤 = `spots` 里 `path` 为空的一行，不写文件；`/沉淀` 或用户自己建同名笔记时沿用它的 id。**新增读 `spots` 的地方要想清楚要不要算占位**：复习 / 建议用 `PRACTISED`（练过才算），知识库 / 推荐 / 手写笔记证据用 `path IS NOT NULL`。没在用的占位由 `scan_vault` 里的 `prune` 清掉。
  - ✅ `vault/quiz.py`（D67 `/测验`，仿 D64 由 agent 主导）：题型由代码定并锁在 kv `active_quiz`，提示次数由 `quiz_hint` 计，`quiz_grade` 的 quote 只在本题出题之后的用户原话里核对；结果 × 提示 × 题型 → grade / level 用 `mastery.grade_answer`。level 只有测验答错会降（`drop_to`），对话证据不降。
  - ✅ `vault/misconceptions.py`（D68 误解）：和 `questions` 分开；suspected（对话）/ active（测验）→ repairing → 隔天无提示答对迁移题才 resolved，状态只由代码推进。
- 目标与决定（2026-12-15，D73，排期 G1–G4，全部完成）：
  - ✅ `myagent/personal/goals.py`（G1）：目标 = `tasks(kind='goal')`，模板（research 科研跟踪 / learning 学习目标）和设置放在 `constraints`；`goal_propose` 只出草稿卡，`/目标 confirm` 或卡片按钮才建；上限（科研 3、学习 5，暂停的也算）在草稿和确认时各查一次；暂停 = `status='paused'`（不算 `OPEN`）。目标自主档位 suggest / confirm / auto，实际执行一律经 `goals.effective_level(目标, 工具档位, 全局权限模式)` 取最严，不要单看目标档位。代码里叫 goal，不叫 workspace。
  - ✅ `myagent/personal/memory/decisions.py`（G1）：`decisions` 表和 `memories` 分开（结论 + 理由 + 前提，每条带用户原话 quote，前提带检索词）；`decision_propose` 的 quote 由 `tool_guard` 在当前会话的用户原话里核对，`/决定 <结论> 因为 <理由>` 是用户亲手敲的、不再核对；确认才写库，取代 = `superseded` + `valid_to` + `superseded_by`（默认 28 天后复盘），撤回 = `retracted`，都不物理删；`/memory export` 一起导出。
  - ✅ `myagent/personal/research.py`（G2）：研究卡片 `Research/<课题>.md`（agent 只写骨架，之后归用户，每轮只读）+ agent 自己的 `Research/<课题> · 文献对照.md`（由 `goal_papers` 表整份重写，表是唯一来源）；`notes.kind` 加了 `research`（`_migrate_notes_kind` 重建表、留 `.bak-before-d73-notes`）。每周一轮 `run_goal`：顶会池（有摘要的）+ `fetch_arxiv_window`（目标检索词、上一周、不限分类，网关的 `goal_arxiv` 只有 cli 注入真实的）→ 代码粗筛（命中检索词 / 前提检索词，向量排序，每轮细看 ≤ 15，其余记 skipped 不再看）→ `judge_paper`（隔离分读器，依据必须是摘要原文，核对不过就降级，输出经 `scrub_summary`）→ `alert_kind` 按 `alert_on` 定告警。告警进 `goal_alerts` 排队，`check_urgent_deadlines` 里排在截止日 / 出发之后抢第 3 条配额，没抢到的由 `brief_sections` 放进第二天早报置顶；周报存在 `goal_runs.digest`，只进一次早报。文献表只在 `goals.effective_level(...) == "auto"` 时写。周日 23:30 的 `goal-weekly` 任务、开机补跑 `due_for_weekly`、用户的 `/目标 run`（结果走 `deliver_user`）。新数据源照 `arxiv_candidates` 的样子转成 `{key, source, title, url, abstract, published}`，别让模型看到原文。评测 `eval/goal_tracking.py`（20 条合成前提用例 + 用户按 `goal_papers_template.jsonl` 标的论文，`--rescore`）。
  - ✅ `myagent/personal/learning.py`（G3）：学习目标 = 已确认的路径 + 截止日 + 验收。进度现算（`status`：剩余步骤、含今天的剩余天数、每天配额 = ceil(剩余 ÷ 天数)、上限 `daily_cap` 默认 3、按建目标到截止日线性推进算落后几步），不写回库；确认目标时把路径的 TTL 清掉（截止日管）。planner 的 1.5 档由 `plan_items` 给今天的步骤 / 验收提醒，目标里排在以后几天的步骤不再当“到期复习”提前塞进来，被目标包住的路径不再单独给“下一步”；暂停的目标让路径回到普通路径。验收：路径全部达标后 `/测验 <目标或路径>` 出一道锁死为迁移题型的题（item 带 `goal_id`），`quiz.grade` 之后交给 `record_acceptance`，无提示答对才把目标和路径标成 done。排不开 / 过了截止日由 `evening_section` 在晚间问，三种调整是 `goal_deadline / goal_skip / goal_cap`（模型调要审批，`/目标 deadline|skip|cap` 是用户命令）。每周日 `goal-weekly` 顺带 `run_weekly` 写学习目标的周报（不调模型），和科研周报一样经 `brief_sections` 进周一早报。
  - ✅ G4 桌面端“目标”页：`myagent/personal/goal_view.py`（只读拼数据：列表 + 详情，科研目标有研究卡片各节、待决定告警、文献对照、跳过数，学习目标有进度 / 今天的步骤 / 验收，两者都有决定时间线、运行记录和最近 7 天成本）+ `gateway.goals_request`（本机渠道 `goals_overview / goal_detail / goal_action`，按钮走 `goal_update / goal_level` 这两个 Action 和 `_start_goal_run`，等同用户命令）+ `desktop/renderer/js/goals.js`（左列表右详情，外部文字一律 textContent；“去对话里决定”只把告警要点填进输入框，由用户自己发）。
- 推荐验证与记忆可见（2026-12-16，D74，排期 M1–M4）：
  - ✅ `myagent/personal/daily/labeling.py`（M1，A3）：桌面端“论文标注”页的后端。一组 20 篇、只抽有摘要且没推过的顶会论文：先随机抽一半（无偏样本），再轮流取五种排序（`keyword / lexical_sum / lexical / hybrid / vector`，`lexical_sum` 是 D63 之前的累加公式，由 `rank.py` 的 `feedback_agg="sum"` 复现，只给评测和抽样用）的前列补满，组内打乱、界面不显示来源。标注存 `paper_labels` / `paper_goal_labels`，**不进推荐画像**：排序代码不要读这两张表；评测画像用 `profile_feedback(exclude_keys=...)` 剔掉标注论文自己的按钮。网关 `labels_request`（本机渠道 `labels_overview / labels_set / labels_undo / labels_batch`），前端 `desktop/renderer/js/labels.js`（1 / 2 / 3 快捷键，外部文字一律 textContent）。评测 `python -m eval.recommend --labels`（五列 AUC + bootstrap 区间、随机半集，正负各 ≥ 40 才下结论；真实库先拷到临时目录再开，`snapshot_store`）；`python -m eval.goal_tracking --from-db` 把目标相关度标注导出成 G2 用户标注集。
  - ✅ M2（A4 后端）：事实抽取的 JSON 多一个 `quote`，`facts.verified_quote` 在这批用户原话里核对（忽略空白标点大小写、≥ 4 字、还要过写入过滤），通过才存进 `source.quote`，`source.qv=1` 标记“核对过”（原话覆盖率只算这些）；对不上照样存事实。内核 `agent.CURRENT_RUN`（ContextVar，run 开始设、结束复位）给出当前会话文件名和用户消息在日志里的下标，`store.log_recall` 读它写进 `recalls.session / turn`，`via` 区分每轮召回（recall）和模型的 `memory_search`（tool）。`memory/denials.py`：`/memory deny <id>` 只能否认归纳（reflection），停用 + 在 `memory_denials` 存单位向量；`reflect` 和 `/dream` 产出前过 `denials.check`（余弦 ≥ `DENY_SIM`=0.85 就挡、记 `DENIED` 事件），`/memory enable` 恢复时撤掉否认。新增产出推断的地方也要过 `denials.check`。指标 `quote_coverage` / `denials`；阈值评测 `python -m eval.denials`（只调向量模型）。
  - ✅ M3 桌面端“记忆”页：`myagent/personal/memory_view.py`（只读拼数据：关于我 = 核心块 + 待确认的 /dream 提案 + 归纳和依据 + 否认列表，事实 / 决定 / 经历；按空间、关键词（含原话）筛，可看已停用的；每条的“最近被参考”从 `recalls` 倒着找，会话名只放行主会话文件名）+ `gateway.memory_request`（本机渠道 `memory_overview / memory_action`；按钮直接走 `memory_command` / `_dream_command` / `decision_retract` Action，等同用户命令）+ `desktop/renderer/js/memory.js`（“忘掉”先弹确认；“打开那次对话”经 `sidebar.openPage` 切到对话页再 `loadHistory`）。记忆页默认两边都列出来，可以筛，也在这里改分类。
  - ✅ M4 对话里“本轮参考了 N 条记忆”：`history.items(events, refs)` 给每条消息带 `turn`（这一轮用户消息在日志里的下标），`refs` 只挂在每轮最后一条回复上（`memory_view.refs_by_turn` 按会话汇总 `recalls`）；回复发出后网关 `_send_refs` 给有 `send_refs` 的渠道（只有本机渠道）发 `refs{session, turn, count}`；展开时 `memory_refs{session?, turn}` 现取（`memory_view.turn_refs`：文本是记忆库现状，改写过标 superseded、停用标 disabled、忘掉的不给文本）。只说“参考了”，不声称模型用了。`store.forget` 顺带抹掉召回日志里的文本快照和否认记录。
- 实测修复（2026-12-22，D75）：
  - `myagent/progress.py`：shell 的实时进度。`tools.shell` 边跑边读输出，`ProgressWatcher` 解析 git / curl / `NN%`，`Invoke-WebRequest` 没有输出就看 `-OutFile` 文件大小；`with_git_progress` 只在命令位置给 git clone / fetch / pull 补 `--progress`。工具里要报进度就调 `report_progress(text, percent)`（ContextVar，`Agent.execute` 设好），经事件 `tool_progress` 转给本机渠道；**只给人看，不进会话日志和模型上下文**，工具结果用 `collapse_cr` 收拢。还在推进的下载不按 timeout 掐断（最长 1 小时）；中断时 `_kill_tree` 连子进程一起杀。
  - 确认卡片一律经 `gateway._emit_card` 发：对话的一轮 / 一条命令里先排队（`_CARDS`），回复发出后 `_flush_cards` 再发。**新增预览卡片不要直接调 `ch.send_card`**，工具返回给模型的话写“会跟在你这条回复后面”。`orbit cmd / ask` 收到 reply 就断开，`cards_before_reply` 的渠道例外。
  - 用户中断一律走 `gateway.stop_run()`：渠道有 `return_input` 时，没得到回应的插话（`Agent.take_unanswered`）退回输入框（消息 `input_returned{texts}`）；飞书没有输入框，照旧写进会话日志。
  - 遍历学习目录用 `ptools.walk_files`（跳过 `SKIP_DIRS`、打不开的目录不抛错），不要用 `Path.rglob`。
- 我的画像（2026-12-22，D76，排期 U1–U3）：
  - ✅ U1 只读版：`myagent/personal/profile_view.py`（只读拼数据：不建表、不写库、不调模型）+ `gateway.profile_request`（本机渠道 `profile_overview / profile_spot / profile_calendar`；日历要联网，由 `LocalConn.spawn` 另起任务，断线就取消）+ `desktop/renderer/js/profile.js`（总览 / 学习 / 生活 / 谁能看到）、`profile-scene.js`（时间轴和遗忘曲线，几何是纯函数）、`profile.css`（类名统一 `pf-`）。画像短语由 `gist` 从原文截开头一句，**只截取、不改写、不让模型润色**。“先练什么”取 `planner.plan_candidates` 里第一件学习类的事，和早报用同一个排序，不要另写一套。没作答过 retention 给 None，刚答完显示“刚练过”，不给平均掌握度。日历只给起止时间，标题、地点和订阅链接不出网关，出错只给错误类型。“谁能看到”写的是自动召回的真实规则，改了 `scope.quota` 或 `manager.recall` 要同步改 `_visibility`（`tests/test_profile_page.py` 会核对）。按钮只跳转或经 `sidebar.draftInChat` 填输入框；**以后给这个页面加写操作，要走已有的 Action / 命令，不要在这里另开写入口**。
  - U2（每门课怎么教、什么讲法管用）、U3（空档借用一次）还没做，先用一周再定。
- 一个对话、自动分主次（2026-12-23，D79）：
  - `MemoryManager.by_side` 由网关打开；评测和离线脚本默认不分，保持和以前的结果可比。`last_lead` 是最近一句话的主边，只用来选画像块、决定带不带知识点、要不要抽掌握度证据、发不发学习建议；**不要拿它当权限边界**。
  - 画像块 `study_profile / life_profile` 的内容只经 `core.render_side_profile` 进 `<context>`，`render_core` 只写说明；不要把它们的内容放进 system prompt（不变量 2）。语气规则在 `prompts.py`，是固定的一句，不按主边换。
  - 改了 `scope.quota` 或 `manager.recall` 的规则，要同步改 `profile_view._visibility` 和 `selfdoc.OVERVIEW`。评测 `python -m eval.space_sides --real`（召回）和 `--only-labels`（分类），可以同时跑。用例是合成的，不要把真实提问写进仓库。
- 记忆轨道图与桌面端换装（2026-12-23，D78）：
  - 旧数据里的 `travel` 由 `store._merge_travel_space` 并进 `life`，新代码不要再写；行程、差旅 agent、`travel` 模块开关是功能名，照旧。
  - `myagent/personal/home_view.py`（`home`）：顶栏和空白页的摘要，学习和生活各最多两条，只读、不调模型、不联网，只给用户看。`memory_view.graph`（`memory_graph`）：轨道图数据，连线只来自 `memories.evidence` 和已采纳的 `/dream` 提案，**不要用相似度补线**。
  - 桌面端：`home.js`（今日摘要、空白页的建议和提示语；新页面写进 `sidebar.GROUPS`）、`orbit-layout.js`（几何，纯函数；D80 起是留空的环带：环带半径在 `RINGS`，环间距必须一样宽，扇区两边让出的宽度用 `trim` 算，`test/orbit.test.mjs` 会核对）+ `memory-graph.js`（画布和交互）、`welcome.js`（欢迎页，`HOLD` = 停留时间；`sample / launch` 是纯函数）。颜色 token 都在 `style.css` 开头，强调色只有一套，`--study / --life` 只用来标记内容属于哪边；`--bg` 要和 `main.js` 的 `OVERLAY` 一致；`profile.css` 的 `--alert` 是“需要注意”的暖色，不要用强调色代替。标志用 `assets/orbit-mark*.png`（从设计稿抠的透明底），字体在 `assets/fonts/`（OFL）。
- Personal Agent CLI（D55）：`myagent/pa/`（`client.py` 连接与协议、`daemon.py` 单实例锁 / start / stop / status / autostart、`tui.py`（D60：全屏、输入框固定在底部，对话区自己滚动；`View` 是纯渲染状态，`ChatControl` 管对话区，测试直接驱动它们）、`theme.py` 配色与消息块（D59，`PA_THEME=dark|light`，颜色只写 `#RRGGBB`）、`clipboard.py`（D64，Shift+拖选和 `/copy` 写系统剪贴板）、`__init__.py` 子命令与别名），`pyproject.toml` 注册 `orbit`（D72 由 `pa` 改名，包名仍是 `myagent.pa`；登录自启计划任务叫 “Orbit Gateway”，`daemon.LEGACY_TASK_NAMES` 兼容旧名）。网关是唯一负责调度和写库的进程；`pa` 只是客户端，所有操作经本机渠道交给网关。新增斜杠命令时同步改 `gateway.COMMANDS`（/help 和 pa 的补全都来自它）。
- 评测：`eval/`（保留 LongMemEval 与 `zh_cases.jsonl`，`run.py` 每题跑完立即追加写入 `--out`，中途停掉可续跑；✅ R5 注入评测 `injection.py` + `injection_cases.jsonl`（dev / heldout 两个 split，heldout 只用来验证、不拿来调 prompt；打分确定性，`--rescore` 可不调模型重算），结果与局限写在 `R5_injection_report.md`；✅ R6：`run.py` + `systems.py` + `judge.py`（LongMemEval，数据放 gitignore 的 `data/`，结果在 `runs/lme/`，同一个 `--out` 可断点续跑）、`recommend.py`（论文推荐离线回放，只读 `memory.db`、按时间防泄漏）、`space_sides.py`（D79：自动分类、主次判断、有没有漏；取代空间泄漏率探针）、`calibrate.py`（judge 盲标校准）、`robust.py`（评测专用：限流退避，被记忆管线吞掉的失败按题记账、记 error 不进分母——接真实 API 的新评测都要包它），结果与局限写在 `R6_report.md`）；✅ D65 防呆测试 `foolproof.py` + `foolproof_cases.jsonl`（真实模型，key 只从环境变量 `FOOLPROOF_API_KEY` 读、不读 `.env`；每条用例一个临时网关，确定性检查，结果在 `runs/foolproof/`）；✅ D67 判分校准 `quiz_grading.py` + `quiz_grading_cases.jsonl`（32 条人工标注，测主 agent 调 `quiz_grade` 的一致率、放宽率、原话核对、误解查准查全，包 `robust.py`，`--rescore` 不调模型重算）；测试：`tests/`。
- 单向依赖铁律：内核不能 import personal 层；personal 层（含 `daily/`、`vault/`、`life/`、`skills.py`）只通过钩子（`event / before_run / before_tool / after_tool / run_end`）和工具挂上去。

## 跑测试

- `python -m pytest tests`。测试一律离线，使用 `FakeLLM`、`HashEmbedder`、`FakeChannel`、`FakeClock` 及假数据源 / 临时目录（`tmp_path`），不联网、不调真实 API、不读写 `PA_HOME` 或 `PA_VAULT`。
- 用装了 `requirements.txt` 全部依赖的 conda 环境跑测试。base Anaconda 缺 `lark_oapi`，会让 `test_feishu_api_failure_raises_instead_of_only_logging` 失败，这是环境问题，不是代码回归。2026-12-23 D79（一个对话、自动分主次）之后的基线：474 个测试（另有 `desktop/` 下 `npm test` 21 个前端测试），conda 环境 `General`（依赖齐全）全部通过。
- 改循环、会话、记忆、隔离分读器、Vault 写入、skill 白名单、空间过滤之前先跑一遍测试；改完再跑一遍。新行为和安全不变量必须配测试。
- 测试文件含大量中文：只用 UTF-8 读写。不要用会经过 GBK 转码的工具或管道改它们（12-07 曾因此损坏 5 个测试文件）。

## 必须保持的不变量

1. 每个 `tool_call` 都要有 tool 结果：中断、取消、审批拒绝、steering 跳过、skill 白名单拦截时都要补写。
2. 模型可见的内容都要落进会话日志（system prompt 变化、召回块、skill 列表变化）。不要把每轮变化的内容放进 system prompt。
3. 记忆抽取、掌握度证据与 `/dream` 画像归并只读用户原话（会话事件的 `raw` 字段 / `origin="owner"`）、复习作答和用户在 Vault 里的手写笔记，不读召回块、助手回复、工具输出或外部内容；`/dream` 只产出待确认提案，绝不静默覆写核心块。
4. 记忆的改和删是软操作（`valid_to` / `superseded_by`）；只有 `forget` 物理删除。
5. 主动消息的发不发、发几条由代码决定：系统发起的固定两条（早报 + 晚间），第 3 条配额只留给 24 小时内的截止日或出发时间，以及目标告警（D73：截止日优先，没抢到配额的告警顺延进第二天早报置顶）；用户要求的提醒（`reminder_add` / `cron_add`）走 `deliver_user`，不占配额、不受安静时段限制，投递结果记进 `reminder_log`（D56）。
6. 回复路径上不加记忆相关的模型调用（以哪边的记忆为主也由代码判断，不调模型）；后台记忆任务失败不能影响对话；定时任务的 run 只能用只读工具。
7. 外部原文只进隔离分读器（`quarantine.py`，无工具 LLM）：有工具的 agent 只看到固定 schema、字段限长的 `untrusted` JSON；邮件截止日只进 `reminders` 候选池，不写 `facts`，推销 / 续费类不进；只有邮件里明确写了、能解析、还没过的截止日才进，早报只提过去 24 小时收到的邮件且每封只提一次（D61）。分读器输出的摘要里，链接、域名和 snake_case 标识符由代码隐去，钓鱼类的截止日由代码清空（D62）。例外是差旅 agent（D58）：只有只读查询工具，读的是代码裁过字段、限过长的查询结果，产出经代码校验后才给主 agent。
8. agent 只写 `PA_VAULT` 下 `Spots/`、`Papers/`、`Playbooks/`、`MOC/`、`Research/`（D73 研究卡片）五个目录；用户手写笔记只读；agent 写过的文件若被用户改过（文件 hash 与 `agent_hash` 不一致），`owner` 变为 `human`，此后 agent 只能提议修改。能读不能写的文件（D69）：`write_note` 只改写入目录 `_forks/` 下的副本，`note_copy_back` 每次经用户审批才在原文件旁存成 `*_fork` 新文件，绝不覆盖原文件。
9. skill 采用渐进式披露（system prompt 只列名字和一句话描述）；执行期间 `before_tool` 只放行白名单工具；skill 的启用与升级必须经过用户审批。
10. 不接入任何实习公司的账号、邮箱、日历、文档或代码仓库；所有记忆与核心块写入均经 `memory/write_filter.py`（含 `PA_BLOCKED_KEYWORDS`）硬拦截密钥、高敏证件与公司边界词，审计日志必须脱敏。
11. 分主次，不隔断（D79）：facts、episodes、reflections、任务、账目都带 `space`；自动召回由代码按每句话判断学习 / 生活的主次、分名额，召回日志记主边（`lead:…`）；`memory_search` 默认两边都查，不需要审批；用户改了分类，下一句话就生效。账目（`ledger`）不是记忆，不进 facts 抽取。
12. 系统没有下单、支付、对外发消息的能力：出行类数据源（12306、天气、地图 POI）只接只读查询，不登录账户、不下单、不做价格监控、不定时轮询余票；不接打车、记账类平台。新增工具前先对照这一条；差旅只做行程规划，记账只做手动记录。

## 风格

- 注释和 docstring 用中文，解释“为什么”，技术名词保留英文。
- 新工具：失败抛 `ToolError`（文本会原样给模型看），只读工具标 `read_only=True`，结果来自外部的标 `untrusted=True`。要审批、但光看参数看不出后果的工具，给 `describe`（审批卡片第一行）；只该在模型调用时做的核对（比如对照用户原话）写成 `Action.tool_guard`，不要塞进斜杠命令也会走的 `run`。
- 确定性逻辑用代码算：早报版面/条目数/排序、兴趣画像打分、掌握度数值（`level` 和半衰期 `R`）、学习计划筛选、学习 / 生活的主次判断、记账分类与汇总、行程日期解析、自主权档位、指标都由代码计算，LLM 只做受控抽取、摘要和润色（比如写行程草稿的文字）。
- 时间一律用用户时区（`clock.sched_zone()` / `Clock.now()`），不要写 `datetime.now()`、`.astimezone()` 或不带 tz 的 `datetime.fromtimestamp()`：本机是 UTC-8，用户按 UTC+8 生活（D50）。
- 每次模型调用都要记 token 用量（`llm_usage`，带调用方）；trace 只存指向会话日志的引用和短预览，不重复存全文。
- 不要往真实的 `PA_HOME` 或 `PA_VAULT` 里写测试数据；测试用临时目录。
