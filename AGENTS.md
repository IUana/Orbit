# AGENTS.md

给在这个仓库里工作的 coding agent（包括 Orbit 自己和 Claude Code）的说明。

产品名是 **Orbit**（D72）：界面、人设、命令（`orbit`）、README 用这个名字；仓库、Python 包 `myagent`（含 `myagent.pa`）、环境变量前缀 `PA_*`、`PA_HOME`、默认知识库目录“MyAgent 知识库”这些数据层的名字不改，改了老用户的数据和配置就找不到了。

## 环境

- Windows 10，shell 是 PowerShell；Python 3.11+（conda）。命令用 PowerShell 语法，路径注意反斜杠和中文。
- 核心依赖：`openai numpy python-dotenv jieba lark-oapi tzdata mcp pytest`（清单见 `requirements.txt`；`mcp` 只在差旅 agent 连 12306 时用，测试不需要；`pypdfium2` 给论文深读读 PDF，不要换成 AGPL 的 PyMuPDF）。第二阶段优先使用标准库（`imaplib`、`email`、`tomllib`、`xml.etree.ElementTree`、`urllib`），按需引入 `feedparser` / `icalendar` / `inspect-ai`。`tzdata` 是 Windows 上 `zoneinfo` 解析 `Asia/Shanghai` 的前提。
- 密钥与本地敏感配置只放在 `.env`（`LLM_* / BG_LLM_* / QUARANTINE_LLM_* / REVIEW_LLM_* / EMB_* / FEISHU_* / PA_* / PA_BLOCKED_KEYWORDS / MAIL_* / CAL_*`），不要读取、打印或提交 `.env`。**绝不接入实习公司的任何账号、邮箱、日历、文档或代码数据。**

## 结构

三层结构（D83，12-24 至 12-25 重构完成）。目标是“加或删一个功能只动它自己的目录”：新功能写成扩展，底座只在两个以上扩展都要用时才加东西。

1. **内核** `myagent/`：`agent.py llm.py tools.py progress.py prompt.py session.py compaction.py`（会话日志的修复都在 `Session` 里：半行、坏行、没有结果的工具调用，D97；**读日志一律走 `Session`**，不要自己按行解析），加上 `cli.py __main__.py`（启动入口）和 `shadow.py`（影子流量，默认关）。
2. **底座** `myagent/personal/`：网关、渠道、记忆（含决定）、调度和主动消息配额、审批、外部内容隔离、早晚报骨架、任务表和目标框架、设置。不含任何具体业务。
3. **扩展** `myagent/extensions/<名字>/`：`learning`、`life` 是官方扩展；`papers feed mail travel invites research judgment review skills coding feishu` 是可选扩展。用户自己写的放 `PA_HOME/extensions/`。

依赖方向：内核不 import 底座；底座不 import 扩展，也不写死它的名字；扩展之间只能在清单 `requires` 里声明、只能 import 对方的 `api` 模块；全部模块之间没有循环引用。两个以上扩展都要用的东西放进底座。这些由 `tests/test_extensions.py` 用 AST 检查；拿掉任一自带扩展的目录都要能跑，也由它测。

### 扩展接口（`ext.py` · `manifest.py` · `modules.py`）

- 一个扩展 = `extension.toml`（标题、说明、`requires`、`[commands]`、`[files]` 改了会重新加载这个扩展、`[live_files]` 每次用都重新读；自带的还能写 `official` / `always`、`[settings.环境变量名]`、`[switches]`、`[cli]`、`[names]`，字段说明在 `manifest.py`；没启用时只读它）+ `__init__.py` 的 `register(orbit)`。登记的方法有 `action / tool / command / card / on / job / request / goal_template / occasion / setup_question / channel`（`setup_question` 是首启向导里多问一句，`channel` 登记一个渠道、只限自带扩展：渠道收到的话就当是用户说的），方法和事件的说明就在 `ext.py`（`ExtensionAPI`、`EVENTS`），写法见 `examples/extensions/README.md`。事件只有 `EVENTS` 里那些，确实需要时再加。
- 网关只经 `gw.ext`（`collect / gather / first / flat / command / card / request / job / page`）向扩展要东西。一个扩展出错只少它那一份；例外是 `guard`：检查出错当作不放行。
- 顺序由 `order` 定，小的在前。早报：10 目标告警 · 20 日程 · 25 邀约 · 30 论文 · 40 目标周报 · 55 重点清单停了什么 · 60 今日计划 · 70 记账 · 100 其他 · 1000 画像提议和错过的提醒。晚间：10 计划回顾 · 20 论文反馈 · 30–34 学习 · 40–44 复盘和 Skill · 50 学习目标 · 60 判断 · 70 任务 · 72 邀约 · 80 重点清单要问的 · 81 过了日子还在跑的 · 90 老没守住的规则 · 100 其他 · 110 邮件截止日 · 1000 结尾。`urgent`：邮件截止日 10 → 出发 100 → 见面出发 110 → 目标告警 1000，每条是 `{text, source, sent, spare?}`，真的发出去才调 `sent()`。
- 开关是 `PA_MODULES`（`modules.py`，名字从清单里合并；`learning` 也能关，只有 `life` 带 `always`）。值里只写开着的名字；清单里有 `unlisted` 的是后来才拆出来的功能，关掉时写成 `-名字`，这样老用户的旧设置不会少功能。没设置过 = 只开官方的；用过旧版又没设置过的人，由 `onboarding.keep_old_modules` 在升级后第一次启动时把“全开”写下来。关掉只是工具、命令、页面和早晚报里那一段消失，数据不删。
- 扩展自己的设置项写在清单的 `[settings.*]` 里，用的时候调 `orbit.setting(键)` 现取，要由代码写回就用 `orbit.save_setting`（只能写自己的键），**底座不要出现它们的键名**（有测试）。开关和改设置都经 `ext.follow` 当场生效：有任务在跑就记着，这轮结束时 `settle` 再换；扩展因此可能随时被卸掉重装，状态放 `orbit.store`，不要只放在内存里。
- 工具的自动档（`auto=`）、学习 / 生活归属（`space=`）、那一轮不进记忆（`not_memory=`，不抽取事实，整理经历时也跳过）都在登记时给。`autonomy.AUTO_WRITES` 只放底座自己的操作（`tests/test_actions.py` 核对）。
- 本地扩展的代码和用户同权限，所以只有用户能用 `/ext enable <名字> <确认码>` 启用，**不要给模型加启用扩展的工具**。内容指纹存在 kv `ext_trust`，文件变了就不加载、通知用户；它登记的 `auto` 不算数，写操作一律审批；`order` 不能排到 100 之前。

### 底座 `myagent/personal/`

- **网关** `gateway.py`：唯一负责调度和写库的进程。它只管组装、收消息和跑主会话，不超过 1000 行（有测试）；其余在旁边四个模块：`commands.py` 斜杠命令、`card_actions.py` 卡片按钮、`jobs.py` 早晚报和定时任务、`delivery.py` 主动消息和配额。
  - 卡片按钮的处理函数返回 `{text, tell?}`，由它自己说清结果；要读写很多文件的写成 async，渠道会等它做完再说结果，窗口先关了也照样做完；结果点下去就知道的，在登记时用 `toasts` 给一句话，渠道不要自己写文案。
  - 确认卡片一律经 `_emit_card` 发（扩展用 `orbit.show_card`）：对话的一轮 / 一条命令里先排队，回复发出后再发。命令触发的卡片发回敲命令的渠道（`_ASKED`），不是上一轮对话的渠道。**不要直接调 `ch.send_card`**，工具返回给模型的话写“会跟在你这条回复后面”。卡片本身用 `cards.py` 拼（`preview / card / button`），不要手写飞书的 JSON；要突出的按钮写 `primary`，桌面端照着画，都不写就都一样。`orbit cmd / ask` 收到 reply 就断开，所以 `cards_before_reply` 的渠道先发卡片。
  - 发不出去（D86）都在 `delivery.py` 处理：第一次失败用 `_pop_here` 在本机弹一次，补发由 `jobs.resend`（每 5 分钟，先问 `reachable()`，连不上就不写也不发）做，**不要在别处另写重试**。欠着的早晚报只从 `owed_briefs()` 取，它管开关和“只补当天”。旧会话的整理经 `memory.archive_later` 记账，没做成的由 `redo_archives` 每小时重做；`episodes.py` 要整段做完才写库，不然重做会重复。
  - 用户中断一律走 `stop_run()`：渠道有 `return_input` 时，没得到回应的插话退回输入框；飞书没有输入框，照旧写进会话日志。运行中到的消息由 `Inbound.if_busy` 决定：`steer`（默认，飞书）插进这一轮、`queue` 排到下一轮、`interrupt` 打断；排队只走 `_hold`，打断是 `_hold(first=True)` + `stop_run(keep_queue=True)`，不要另写一套。
  - 主会话一天一段（D90）：换不换只看 `needs_reset`（看第一句的时间），凌晨换；**不要加回“空闲多久就换”**。会话收尾（`archive` 事件）一天只有夜里一次，要用当天说过的话就直接读 `orbit.session`。
  - 新增底座的斜杠命令时同步改 `COMMANDS`；扩展的命令写在自己的清单里。
- **不丢**（D97）：`mailbox.py` 用户的话先存再处理，`recovery.py` 重启后对账、把没办完的接上，`approval.py` 的审批没点留 24 小时。
  - 收到的话一律走 `gw.submit`，它返回之前已经存好；会重复投递的渠道给 `source_id`，等它返回再告诉对方“收到了”。编号用 `meta={"inbox": …}` 跟进会话日志，**对不上时以日志为准**。新增一种“这句话处理完了”的出口，要调 `mail.done`，不然重启后会再处理一遍。
  - 命令不自动重做；同一句最多自动处理 `MAX_TRIES` 次。要告诉用户的话用 `recovery._tell`，它会等到有地方可发，也记进对话。
  - 过后才批准的那一步由代码执行（`Agent.run(calls=…)`，调用编号 `approved-<编号>`），走完整的 `before_tool`，参数和存着的对不上就不算批准。**不要给模型加批准审批的工具**，审批编号也不要重新从 1 数。
  - 钩子返回 `Later` 表示“这一步先不做”，不算出错。
- **接着跑**（D97 第 2 步）：`steps.py` 每一步写操作做没做完（表 `steps`，一轮结束就清），`unfinished.py` 断在半路的那一轮接着做还是先问。
  - 写工具默认当成“只写数据库”：整个调用攒成一次提交，数据和“做完了”的记号要么都在、要么都不在（`memory/db.py` 的 `Db.hold / release`，工具里照常写 `with db`，但 `with db` 里面不要 `await`）。**会动文件、跑命令、动别的程序的，登记时必须标 `outside=True`**，不然断在一半会被当成没做、再做一遍；没标就写文件的，测试会失败（`tests/conftest.py`）。
  - 顺手记的账（用量、缓存、召回日志）用 `db.aside()`，不算动过数据。
  - 时间长的工具用 `orbit.save_step / saved_step` 存自己的进度，只存编号、路径、参数；动过文件的再给 `Tool.resume`，说清断在哪里不能放心接着做。
  - 能不能不问就接着做只看 `Unfinished.safe`；用户点了“接着做”，可能只做了一半的那一步也不直接重做，让模型先查清楚。
  - 网关关的时候先自己停掉 `gw.background` 里剩下的任务再退，不要留给 `asyncio.run`（正好有命令刚要启动时会卡住退不掉）。
  - 网关关的时候 agent 的 `leaving` 为真：不写“用户中断”，不收尾，留着重启后接。**用户点的停止不能走这条路。**
  - 跟在回复后面的卡片存在表 `card_queue`，发出去才删（`gw.card_sent`）。
- **后台的长活**（D98 第 2 步，目前只有编码用）：`orbit.run_aside` 起一个和对话各跑各的任务。网关要关（`ext.halt`）、扩展被卸掉时会取消它，**进度要随时存好**；起来以后由扩展自己接着做（`startup`，或者 `register` 时 `orbit.opened` 为真）。
  - 里面的子 agent 用 `run_coder(…, aside=True)`：不进 `gw.active`，所以 `/stop` 停不到它、进度不往对话里发、不挡扩展重新加载；它在 `steps` 里的行标着 `aside`，一轮对话结束不清，跑完才清（断在“跑完了、还没清”的由扩展调 `orbit.forget_steps`）。
  - 要送结果用 `orbit.bring(卡片, 文字, to)`，要问用户用 `ask_user(…, to=…)`，`to` 是派活时的 `orbit.asked_from()`：窗口编号每次连上都不一样，由 `recovery.place` 换成现在开着的窗口或手机。后台问的带 `aside`，两个客户端在一轮结束时都不收起它。
  - `orbit.note` 给主对话补一句“有这回事”。它不算外部内容，**里面不能有文件名、命令输出这些从外面来的话**。
- **页面请求** `pages.py`：桌面端向底座要的数据和按钮（设置、向导、记忆、目标、轨迹、历史、画像、首页），扩展的页面用 `orbit.request` 登记。页面按钮等同用户敲命令，走同一个 Action，**不要另开写入口**。`home`、`tasks_overview`、`profile_overview` 由各扩展交自己那部分。只读视图在 `memory_view / goal_view / profile_view / trace_view / history`：不写库、不调模型；画像短语只从原文截取（`gist`），不改写；“本轮参考了 N 条记忆”只说参考了，不声称模型用了。
- **命令即工具** `actions.py`（D57）：可由自然语言触发的操作写成 `Action`，斜杠命令和模型工具都从它生成，不要单独写命令分支或工具。命中率用 `python -m eval.nl_intents`。
- **记忆** `memory/`：
  - `scope.py`（D79）：每条记忆带 `space ∈ {study, life, global}`，差旅算 life，没有“当前空间”。分类由抽取那次模型调用顺便标，用了标明归属的工具的那一轮由代码定。召回走 `Retriever.recall`（`lead_of` 判主次、`quota` 分名额），后台检索和 `memory_search` 走 `Retriever.search`。`last_lead` 只用来选画像块和决定带不带知识点，**不要当权限边界**。`MemoryManager.by_side` 由网关打开，评测和离线脚本默认不分。改了 `quota` 或 `manager.recall`，同步改 `profile_view._visibility` 和 `selfdoc.OVERVIEW`。代码里叫 space，不叫 workspace，以免和 `PA_WORKSPACES` 混淆。
  - `retrieve.py`（D88）：三项打分，新近度按 `valid_from` 算，**不要改回按上次召回算**（会自己滚大）；自动召回有相对门槛 `STANDOUT`，名额可以空着，`search` 没有这道门槛。改权重或门槛要拿真实提问重放比较，不要只看离线假向量。`expiry.py`：一次性的事带 `source.until`，过后 7 天软停用（事件 `EXPIRE`），用户恢复过的不再停。扩展用 `plain` 事件说“这句话用不着记忆”，拿不准就不要说。
  - 画像块 `study_profile / life_profile` 只经 `core.render_side_profile` 进 `<context>`，不要放进 system prompt（不变量 2）。
  - `facts.py`：事实抽取带 `quote`，在这批用户原话里核对过才存（`source.qv=1`）。`denials.py`：`/memory deny` 否认的归纳，之后同义改写由 `denials.check` 挡掉；新增产出推断的地方也要过它。`store.forget` 是唯一的物理删除，连召回日志里的快照一起抹掉。
  - `episodes.py`（D92）：用到 `after_external` 回复的经历存 `source.tainted`，标不标由 `_outside` 按行号定，拿不准就标；归纳继承它，`/dream` 不用它。**新增把经历、归纳拿给人或模型看的地方，都要带上这句标注**（`Hit.tainted`、`memory_item` 的 `outside`）。
  - `decisions.py`（D73）：决定 = 结论 + 理由 + 前提，和 `memories` 分开。`decision_propose` 的 quote 由 `tool_guard` 核对；用户确认才写库；取代和撤回都不物理删。和独立判断的关系存在 `source.judgment`，经 `judged` 事件问扩展。
  - `personal/dates.py`：从一句话里认“下周五”“1 月 3 日”，学习路径的期限、邀约和重点清单共用；模型不换算日期。
  - `text.py`：`check_verbatim`（用户原话核对）、`evidence_ok`（外部原文摘录核对）、`flat`。
- **压缩** `myagent/compaction.py`（内核，D91）：约 11.2 万 token 时触发。压不成只能少压一次，**不能让用户这句话答不了**；空摘要当失败；这一轮用户说的原话由代码抄在摘要后面。改提示词要用 `python -m eval.compaction` 比过再换。
- **旧对话** `talks.py`（D90）：换会话时带上一段的最后几句（`_last_talk` 钩子，进用户消息、不进 system prompt），只读工具 `chat_history` 翻主会话原文。拿旧对话出来的地方都要绕开 `MemoryManager.unlisted`（不进记忆的那几轮、彻底删除的记忆的原话）；引用过外部内容的回复只在用编号点开时给原文，并返回 `tools.External`。
- **记忆的出处** `origins.py`（D101）：一条记忆出自日志里第几个事件，只算位置、不拿正文；给谁看哪些在 `talks.of_memory`（`chat_history` 的 `at` 填记忆编号，和 `/memory 出处 <编号>` 同一份）。
  - 事实按 `source.events` 那一截里核对过的原话找；经历按整理时记下的 `source.at`，由模型写行号、代码换成事件编号。新增一种会写进 `memories` 的东西，要把 `session` 和 `events` 或 `at` 一起存。
  - 翻出来的边界和 `chat_history` 一样：绕开 `unlisted`，引用过外部内容的回复只给编号。按词找的一律标明“不一定准”，不要去掉。
  - 发现记错了由 `memory_fix.py` 出卡片（工具 `memory_fix`）：原话、数字由代码在日志里核对，**只有用户点了才改**，不要给模型加直接改记忆的工具。改正（`FIX`）和退回旧的一版（`BACK`）都是出一个新版本、日期照旧（`supersede(valid_from=…)`）。
  - 桌面端跳转用 `memory_view.origin`（只给位置和每一版），历史里每条都带 `at`（第几个事件）；要跳到某一句，用 `openOrigin`，不要另写。
  - `/memory 补出处` 给 D101 之前的经历补标，**只由用户点**；只写 `source.at`，对不上就存空的 `[]`（= 补过、没对上），不要改正文。
- **规则** `rules.py`（D89，存取、用起来、卡片）+ `rule_actions.py`（命令和工具）：用户的纠正 = 怎么做 + 场合 + 原话，表 `user_rules`，只经 `rule_add / rule_update` 和 `/规则` 写；“以后怎么做”不要再写进 core memory。
  - 场合的固定清单在 `BASE`，扩展用 `orbit.occasion` 加。`chat` 的写进 system prompt 的 `<user_rules>`；带屏蔽词的由代码执行：**新增给用户推荐东西的地方，条目要过 `rules.allowed(store, 场合, 条目)`**，新增写笔记、写早晚报文字的模型调用，提示词后面接 `rules.for_writing`。
  - 是不是用户原话、有没有说“以后”由 `tool_guard` 核对（`LASTING / ONCE`），不要改成让模型判断。`rule_add` 的说明跟着场合变（`gw.refresh_rule_tool`）。
  - `rule_watch.py` 守没守住：一次没做到 = 哪条规则 + 答用户哪句话的那条回复，代码查出的和用户指出的（`rule_update` 的 missed、后台抽取的 `asks`）按它去重。代码只查字面看得出的（`FORMS / LIMIT / PHRASE`），**拿不准就不查**（`VAGUE / PART`），加一种检查要同时写它的“用户这一轮自己要的”。提醒经 `_turn_context` 放在用户那句话旁边，不进 system prompt。
  - 没说“以后”的纠正存 `rule_hints`，`Watch` 挂在 `MemoryManager.watchers` 上搭抽取事实的那次调用，**不要另加模型调用**；评测不挂，提示词和以前一样。问不问由代码定（两段不同的对话），卡片跟在下一条回复后面、只问一次。
  - `rule_tidy.py` 搬旧的纠正：只在用户要的时候跑。画像行只能整小句地删（`only_cut`），不要放宽成“只删字”：“不要客套”删一个字意思就反了。搬来的不是原话，`quote` 以 `rules.OLD` 开头，显示用 `rules.heard`。
  - 规则放不宽审批和权限。记账归类是另一份（`ledger_rules.toml`），两边不要各存一条。
- **重点清单** `focus.py`（存取、照它走）+ `focus_actions.py`（命令和工具）（D100）：主线 1 件、同时在做最多 3 件、先放着的几件，表 `focus_items`，每次改动记 `focus_log`（能撤回）。`current_focus` 块由它生成，**不要直接写**；以前的文字收在 kv `focus_before`。
  - 用户说出口的由 `focus_set` 当场改（`auto`），原话、期限、是不是只管今天由 `guard_set` 核对；猜的（到日子了、好多天没提）只在晚间问（`order` 80），一晚一件。
  - 要看“这件事归清单上哪一件”用 `focus.serving(store)`，不要另写匹配：先看 kv `focus_links`（连带检查顺便标的），再按名字认。早报的排法只在 `daily/planner.py`；扩展交候选时带 `of`（它属于哪条路径、哪个目标），用户说过“想做的时候再做”的带 `later`。
  - 主线到日子了没回答之前，跟着它的周期任务由 `jobs.py` 先停着，一次性的提醒照发。
- **连带检查** `follow.py`（认、挑、判断、卡片、照着改、放回去）+ `places.py`（有哪些在跑的东西、各自怎么改）（D100）：
  - 认“改了主意”挂在 `MemoryManager.watchers` 上，和 `rule_watch` 一起搭抽取事实的那次调用，**不要另加模型调用**；找到沾边的才多一次后台调用。评测不挂，提示词和以前一样。
  - **只有用户能点**（卡片、画像页、`/重点 改 / 不改 / 还原`），不要加模型工具。改动由 `check` 核对：片段在原文里正好出现一次，新写法里的数字只能来自原文或用户的话；出卡片之后又变过的那处跳过。
  - 新增一种会一直跑下去的东西：底座的加进 `places.inventory`，扩展的登记 `running`（交 `Place`）和 `restore`（放回去），`Place.write / stop` 返回放回去要用的数据。日历、行程、邀约不归它管。
  - 计划文件是不是 Orbit 写的只看 `FileBook`（`write_note` 写完记指纹），对不上就是用户改过、只给建议；改之前备份到 `PA_HOME/backups/notes/`。
  - 没点之前由 `follow.note` 给到点的任务带上用户那句话；`follow.stopping` 里的早报先不排。每晚的 `sweep`（`order` 81）只用代码找过了日子的，不调模型。
  - 挑沾边的先看共同的词，再看意思（`ALIKE`，bge-m3 上量的，换向量模型要重量）。改提示词或门槛跑 `python -m eval.followups`，再用 `--held` 验证。
- **例行检查**（D89）：`jobs.look` 在早报和晚间消息发出前各跑一次，只读；结果存 kv `routine_check`，补发不重跑。**不要再给它单开定时任务。**
- **目标框架** `goals.py`（D73）：目标 = `tasks(kind='goal')`，模板由扩展用 `goal_template` 登记（`TEMPLATES`）。`goal_propose` 只出草稿卡，确认才建；上限在草稿和确认时各查一次。实际执行一律经 `goals.effective_level(目标, 工具档位, 全局权限模式)` 取最严。
- **任务表** `tasks.py`、**提醒** `reminders.py`（D56）：表和增删在底座，命令和工具在 `extensions/life/`。用户任务的增删都走 `ReminderBook`；任务 TTL 到期在晚间询问，不自动删除。`tasks.kind` 在数据库里限定为 trip / path / goal，加新种类要迁移表。
- **早晚报骨架** `daily/`：`brief.py checkin.py planner.py` 只管时间、条数、顺序和版面；`quarantine.py` 是隔离分读器，`fetch.py arxiv.py` 是各扩展共用的只读抓取，`interests.py` 是关注 / 屏蔽话题的读取和匹配（论文和动态共用）。
- **审批与档位** `approval.py autonomy.py`：三档自主权；`PA_HOME/autonomy.toml` 只能把单个工具调严。写记忆要不要确认看整段上下文里有没有外部内容（`session.holds_external()`），不要改回只看这一轮；`tainted` 只管这一轮的回复进不进经历；之后几轮的回复标 `after_external`，照常进经历，但注明 `session.OUTSIDE`（D92）。审批策略一律经 `gateway.policy(mode)` 取；`sandbox` 这一档只给在沙箱里跑的子 agent（`run_coder(sealed=True)`）。代码要当场问用户一句的用 `orbit.ask_user`，没人点就当没同意。桌面端的审批卡直接显示 `describe` 返回的每一行，原样的参数收在“详细内容”里。全局权限模式只能由用户切，不要给模型加切换它的工具。
- **设置** `settings.py`：所有用户可调配置的字段表 `FIELDS`（默认值的唯一来源）。底座的写在这里，扩展的写在它的清单里、由 `EXT_FIELDS` 并进来；取值在 `Config.ext`。读取顺序：进程环境 > 仓库 `.env` > `PA_HOME/.env`。`config_actions.py`：自然语言改配置只走 `config_set`，白名单是 `settings.CHAT_SETTABLE`（底座的同时补 `ALIASES`，扩展的在清单里写 `chat = ["叫法"]`），底座里不用重启的字段在 `settings.LIVE`；`PA_MODULES` 一律要审批。`onboarding.py` 首启向导。缺模型配置时网关以设置模式启动。
- **顺带建议** `suggest.py`：时机由扩展交、节流和冷却由代码定，按钮只能跑提出建议的那个扩展自己的命令（`ext.may_suggest`），不要让模型决定发不发。
- **知识库护栏** `vault.py`：agent 往知识库写文件一律走 `safe_write_vault_file`（不变量 8），文件名用 `safe_name`。遍历学习目录用 `ptools.walk_files`，不要用 `Path.rglob`。
- **自我说明** `selfdoc.py`（D69）：system prompt 里固定的 `<about_myself>` + 只读工具 `self_docs`。改了渠道、审批、记忆、文件边界这类架构，同步改 `OVERVIEW`（`tests/test_selfdoc.py` 核对）。
- **观测** `telemetry.py`（trace、`llm_usage`）、`metrics.py`（只做 SELECT）、`inspector.py`（`/inspect`）、`trace_view.py`（D82 执行轨迹页：span 结束时才落盘，同一层按落盘先后排；取会话日志里的一段一律走 `session_events`；新增一类 span 在 `KINDS / NAMES` 里加中文名）。
- **渠道** `channels/`：底座只带 `local.py`（D55，本机 TCP），别的由扩展用 `orbit.channel` 登记，渠道要实现什么写在 `channels/__init__.py` 顶上。`gw.channels` 里只有启动成功的；`gw.remote_channel()` 是手机那边的渠道（`remote` 为真），底座不要写死渠道名，叫法从 `names.py` 取。启动失败只少它一个。能联网的渠道最好实现 `reachable()`，补发前先问它。本机渠道的 `reply` 带 `running` 表示任务还没结束，客户端不能据此收尾。客户端画好页面要发 `ready`，网关等到它才发没批准的卡片和重启前的事。
- **实时进度** `myagent/progress.py`（内核，D75）：工具里要报进度就调 `report_progress(text, percent)`，只给人看，不进会话日志和模型上下文；还在推进的下载不按 timeout 掐断（最长 1 小时）；中断时连子进程一起杀。

### 官方扩展

- **learning**（学习助理，D66–D68、D73、D76、D77）：
  - `spots.py mastery.py notes.py index.py`：知识点、掌握度、`/沉淀`、每晚扫描知识库。掌握度证据只读用户原话。
  - `prereqs.py`：确认过的先修只写在 frontmatter `requires`；模型推断的边只以 proposed 存库。wikilink 只表示“相关”，不要当先修。
  - `paths.py`：`learn_path` 只出预览；步骤是模型按学习顺序列的“要学的内容”，不限于库里已有的。进度读取时现算，不写回库。期限只由代码 `parse_deadline` 从用户原话里认，“学几天”和“哪天学完”分开（`parse_schedule`）。同一主题的新预览作废旧预览。
  - `placeholders.py`：路径里还没有笔记的步骤 = `spots` 里 `path` 为空的一行。**新增读 `spots` 的地方要想清楚算不算占位**：复习和建议用 `PRACTISED`，知识库和推荐用 `path IS NOT NULL`。
  - `quiz.py misconceptions.py`：题型由代码定并锁在 kv `active_quiz`，`quiz_grade` 的 quote 只在出题之后的用户原话里核对；只有测验答错会降级，对话证据不降。误解状态只由代码推进。
  - `answers.py`（D93）：作答存档 `quiz_answers`、作废 / 改判 / 恢复、旧库补账。一份作答对同一个知识点只算一次：哪句话是测验作答由 `lookup` 按“哪个会话的第几个事件”认，**新增从对话里记掌握度的地方也要先问它**。掌握度的换算只写在 `mastery.advance`，记分和 `rebuild`（从头重放）共用；直接改 `spots` 的等级或半衰期会被下一次重放冲掉。读 `mastery_events` 要带 `voided_at IS NULL`。模型往高改必须摘当时作答的原话，不要放宽。
  - `probe.py`（D95）摸底：只考用户自己挑的步骤，每步一道解释题；答对是“本来就会”（`mastery.KNOWN_HALF_LIFE`），答错只存档、不记分。用 `source` 的 `probe:` 前缀和平常的测验区分，换算仍在 `mastery.advance`。下一题由 `quiz.grade` 直接带出来，**不要改回让模型自己调 `quiz_next`**，它会跳过去自己出题。
  - `teaching.py`（D96）哪种讲法对哪个知识点有用：只经 `teach_note` 记，原话由 `check` 核对，**光说“懂了”不记，拿不准就不记**。它不是掌握度证据；讲法清单 `WAYS` 固定，加一种要同时写用户会怎么提到它。推广成规则只能由用户点卡片。
  - `paper_concepts.py`（D94 ③）论文里值得记的概念：论文页点名要（`paper_read` 的 `want="learning"`）才挑，刚读好的不挑；勾选只有用户能做，**不要加模型工具**，勾过不算掌握。`/测验 论文 <编号>` 先考解释，答对了由 `quiz.grade` 按 `then` 接上应用题。新扩展也想在论文页接一段时，先看 `want` 是不是点名要自己。
  - `goal.py`：学习目标 = 确认过的路径 + 截止日 + 验收。进度现算；全部达标后用一道迁移题验收，无提示答对才算完成。每周日 `learning-weekly` 写周报。
  - `kb.py profile.py`：知识库页和画像页的学习部分，只读。“先练什么”用和早报同一份排序（`orbit.plan()`），不要另写一套。没作答过 retention 给 None，不给平均掌握度。
  - `questions.py`：没想通的疑问，搁置满 7 天在早晚报里提。状态只由用户改（`/疑问`、任务页、飞书按钮、用户说了由模型转达），都是软操作。
- **life**（生活助理，一直开着）：`tasks.py reminders.py` 命令和工具；`ledger.py` 手动记账（`ledger_rules.toml` 的中文键要加引号，那一轮不做事实抽取）；`calendar.py week.py` 只读 ICS，日历只给起止时间，标题、地点和订阅链接不出网关。记账和日历能单独关（`[switches]`）。别的扩展用 `life/api.py`。

### 可选扩展

- **papers**：论文来自顶会论文池 `venue_pool.py` + `venues.py`（各会议官网解析器，每周刷新一次），arXiv 每日抓取默认关闭。官网改版时修对应解析器并更新 `tests/test_venues.py`；不要为了拿数据去绕反爬验证。`rank.py` 排序；`labeling.py` 标注页（D74）：标注**不进推荐画像**，排序代码不要读 `paper_labels / paper_goal_labels`。
  - 深读（D94，桌面端“论文”页，工具 `paper_read`）：`fulltext.py` 取正文（arXiv 网页版 → 正式版 PDF → arXiv PDF，只连 `HOSTS` 里的域名，跳转也重新查；OpenReview、ACM 有反爬验证，不碰）→ `paper_text.py` 解析成一段段带出处的 `Block` → `deep_read.py` 一次分读调用写笔记、再由代码核对 → `library.py` 存取、排队、写进 `Papers/`。
  - **读不到正文就不写笔记**，不要拿摘要充数。每条要点的摘文要在正文里逐字找到，数字要能指到写着它的那一段；核对只看 `Paper.readable()`，不要放宽到参考文献。出处由代码定，不用模型报的。
  - 读的时候不告诉分读器用户的课题；读好了由 `Library.share` 发事件 `paper_read`，对照课题在科研扩展里做，两边互不依赖，论文页后面那一段用插槽 `paper` 画。图不进模型，只给人看。正文、图、笔记都是外部内容：主模型只拿得到“读好了 / 没读成”，`paper_read` 不返回笔记内容。
  - 每天自动读一篇由 `PA_PAPER_DAILY` 开，默认关；备好没打开的满 `STOCK` 篇就停。`complete(effort=…)` 是给读长文用的，不认这个参数的服务会自动去掉重发。
  - 接着聊（D94 ③）`ask.py`：笔记和原文里的东西只经 `paper_ask`（`untrusted`，别去掉）给主模型，只给核对过的中文和出处，**不带原文**。每问一次都读全文，**不要改成只挑几段**，那样就不能说“论文没讲”；没讲、没看全、对不上原文三种情况要分开说。按钮填进输入框的只有编号，不带标题。
- **feed**（D84，动态页）：每天三批（`SLOTS`），`sources.py` / `hn.py` / `github.py` 取数 → `pick.py` 打分、判重、搭配（纯代码）→ `write.py` 分读并写成短文 → `posts.py` 存取、反馈和口味。来源配置在 `PA_HOME/feed.toml`。
  - `focus.py`：主旨和拆出来的话题存 kv `feed_brief`，目标的词存 `feed_goals`。**送出本机的只有 `clean_term` 放行的英文词**（四个以内的单词，过 `check_write`），不要把主旨原文、目标标题、研究卡片或决定的前提拼进请求；没写主旨时画像里的关注主题只在本机比对，不拿去搜。
  - `github.py`（D87）GitHub 周榜：趋势页没有公开接口，一天只读一次（kv `feed_repo_day`），每天最多一条，先看命不命中关注话题再看涨星；改版认不出要抛错，不要悄悄返回空，也不要去绕限制。疑似刷星的按 fork 比例筛（`MIN_FORKS`）。`kind="repo"` 的不算“大事”，来源行不写“发布”。
  - `hn.py` 近 30 天热议：每天最多一条，占一批 4 条里的一条；话题轮着来。`reader.py` 读网页：只读 https 的正经域名，每次跳转重新检查；代理软件的虚拟地址段（`FAKE_IPS`）要放行，不然开着这类软件的电脑一篇都读不到。原文和评论都只进分读器。
  - `discuss.py`（工具 `feed_read`）：读原文再讨论。模型只给编号，地址只从 `feed_posts` 取，不要加能传网址的参数；工具标着 `untrusted`，别去掉。填进输入框的话里**只放编号不放标题**（`draftInChat` 的第二个参数只显示、不发送），否则外部标题会混进用户原话被记忆抽取读到。
  - 试用指标在 `posts.stats`，只算真的滚到过的，从 `feed_events` 算；新增用户操作要记一条事件。
  - 不推送、不进早晚报和首页、不占配额；**不要给它加提醒**。批次一律 `orbit.spawn` 到后台，不能挡住别的定时任务。
  - 挑选和“为什么给你看”由代码定，模型只写标题、正文和话题词。新来源转成 `Item`，`quality` 换算到 0–3 分；判重阈值 `SAME` 换向量模型要重量。
  - 原文地址只从来源数据取，不要用模型写的。AI HOT 的数据只能个人非商业使用：不转发、不长期存（`KEEP_DAYS`）。
- **mail**：只读收取过去 24 小时的未读邮件；`deadlines.py` 存 `reminders` 候选池。
- **travel**（D38 / D54 / D58）：只做规划。`trips.py` 日期、预览与确认、出发提醒（日历标题不进模型：给主模型的预览先过 `hide_titles`）；`travel.py` + `travel_sources.py` 差旅 agent：代码查 12306 / Open-Meteo / OSM，agent 出 JSON，代码校验后渲染，确认由用户做；酒店只有参考价区间，不接绕反爬的抓取。`mcp_client.py`：只做只读查询，子进程在空目录里启动、只继承最小环境变量；拿不到数据抛 `SourceError` 写成“未查询”，不要让模型编。
- **invites**（D85，社交邀约，依赖 life 和 travel）：用户转述一句或 `/邀约 <原文>` → `intake.py` 读成字段 → `way.py` 路上时间 → `compare.py` 对照和出方案 → `view.py` 卡片 → `book.py` 存（表 `invites`）→ `follow.py` 选完以后的事：`reply.py` 拟回复、对方答应后排行程、`todo.py` 逐件处理撞上的安排 → `before.py` 出发前重新核对。
  - **冲突、代价、选择、建议全由 `compare.py` 算，不调模型**，也不要让模型改建议。每条影响有两种说法：`text` 给用户，`model` 给主模型（没有日历标题和邮件内容），新加一种影响两边都要写。
  - 字段只收原话里逐字有的（`verbatim`）；日期、钟点由代码认；认不出就问，不猜。推出来的都进 `assumed`，卡片上标“假设”。存的 `ask` 只有用户说过的，`eff` 才是带假设的那份。
  - 朋友的原文只进隔离分读器，存在 `raw`，办完 30 天清空；出错时不要把它写进日志。用到邀约工具的那一轮不进记忆，只由 `_remember` 记“谁在哪个学校、哪个城市”。
  - 会进会话的话（工具结果、`orbit.tell`、晚间消息）不带日历标题；带标题的只写在卡片和斜杠命令的回复里。
  - “对方答应了”只认用户原话（`guard_agreed`）；答应之前不排行程，省一次差旅 agent 的费用。行程照样只出预览。
  - 回复和通知都是模板，用户自己复制；退票费只列时间点。规则写在 `todo.RULES`，改之前先查 12306 官网，并更新 `CHECKED`。
  - `before.py`：早晚报之前对照一遍日历和行程，新撞上的加进 `todos`（带 `late`），日历上没了的不再问（票没退的照旧）；天气只在前一晚查、值得提才写。**有变化才写，不另外发消息**；出发提醒只有早晚报都没赶上才占第 3 条配额，存成行程的归差旅提醒。用户自己记进日历的那一笔由 `compare.same_thing` 认出来，不算撞上自己。
  - 成绩（`/邀约 成绩`）从 `data.asks`（要用户拿主意几次）、`data.missed`（用户说漏了的）、`rec / chosen` 算；新增要用户拿主意的地方要加 `asks`。任务页的按钮只有“办完”和“取消”，去不去、怎么处理在卡片上选。
  - 按钮接着要发卡片的，用 `value["channel"]`（从哪个渠道点的）发回原处。
  - 别的扩展要查车次、已有行程、两地距离，或者围着一次见面排行程（`plan_visit`），用 `travel/api.py`；都不订票。
- **research**（D73，科研跟踪；D94 ②，对照课题）
  - `card.py` 两个文件：研究卡片 `Research/<课题>.md` 归用户，agent 只在三种时候写：建目标的骨架、访谈后用户确认了、用户点了“采纳”；用户改过的不写。`文献对照.md` 由 `goal_papers` 和 `paper_fits` 两张表整份重写（`listed`，同一篇按标题认、只留精读的）。以“- 借自”开头的行是从论文采纳来的，**不算用户的话**：对照的依据、给主模型看的卡片都用 `own_card / own_text`。
  - `interview.py`：`/课题` 访谈，做法和 `/复盘` 一样；卡片上的每一条由 `guard_quotes` 核对原话。新课题确认时才建目标。
  - `fit.py`：读完一篇（事件 `paper_read`）对照全部填过的卡片，一次分读调用。没填过的卡片不要拿去对照。模型给的每条都要在原文和卡片里各找到一句，**不要放宽**；“怎么改”“往哪走”是推断，页面上要标明。采纳只有用户能点，不要加模型工具。整篇原文的向量用 `embed(…, keep=False)`，不进缓存。
  - `tracking.py` 每周一轮：代码粗筛（其中 `COUNTER_SLOTS` 个名额留给反例）→ `judge_paper`（隔离分读器，只给前提、**不给它所属的决定**，依据必须是摘要原文）→ 按 `alert_on` 定告警。告警占第 3 条配额，没抢到的进第二天早报。真的 arXiv 只在 `orbit.online` 且论文扩展开着时查。新数据源转成 `{key, source, title, url, abstract, published}`。
- **judgment**（D81，独立判断）：只管科研选题和项目取舍。
  - `judgments.py` 账本；`judgment_propose` 只出卡片 → 用户点开始 → 后台检索（`evidence.py`）、单独判断、审阅（`review.py`）→ `validate` 核对 → 存库发出。
  - **判断者的输入只来自锁定的问题、条件、标准和依据**：不要把对话、语气、画像、记忆、旧决定或异议加进 `judge_prompt`。对话模型不能写结论，也不能改结论；页面动作里不要加改结论的。
  - 检索失败只记进 `coverage.failed`，不要悄悄吞掉。arXiv 请求之间隔 3 秒。用户的偏好、决定的结论、研究卡片不能进依据。没配 `REVIEW_LLM_*` 就同模型审，把握最高“中”。
  - 改口只有 `judgment_update` 一条路，四类变化都要带用户原话；只有态度的话走 `judgment_object`。`settle` 挡掉没用到新内容的改动。
  - `record.py`：预测对账和放权。**对错只由用户标**，`judgment_mark` 要审批，不要标成 `auto`；放权没有模型工具，也不要加。
  - 原结论由 `footer` 事件附在回复下面（不进会话日志，存 `judgment_refs`，历史由 `notes` 事件补回）。同一件事靠向量认（`MATCH`，换向量模型要重量：`python -m eval.judgment --match`）。
- **review**（复盘）：访谈由 agent 主导，正文只摘用户原话。升级成 Skill 的门槛只在 `playbooks.why_not_promotable` 一处。
- **feishu**（手机入口，D70 ④）：`channel.py` 用 lark-oapi 的长连接收发，`pairing.py` 配对码。填好密钥、换应用、开关都当场连上或断开。只认绑定的那个人的单聊；没绑定时 `remote` 为假，主动消息和审批走本机。SDK 一个进程只能有一条连接（`_slot` 锁），停的时候要真的断开。只有真的网关（`orbit.online`）才连，**测试和脚本绝不能带着真的密钥连飞书**，会抢走用户网关的连接；测试在本机起假服务器（`tests/test_feishu.py`）。
- **skills**：依赖 review。渐进式披露，执行时 `guard` 事件只放行名单里的工具。
- **coding**（D98）：`delegate_coding`，开发者选项，`PA_WORKSPACES` 为空就没有这个工具（`run_code` 不看它，扩展开着就有）；需要它的评测在临时网关里显式配工作区。默认在后台的沙箱里改一份副本，用户看过再合进原项目。
  - `work.py` 一件任务从头到尾：排队 → `pack.py` 挑文件、换掉密钥 → `box.py` + `linux/` 本机的沙箱（`cloud.py` 是云端的）→ `merge.py` 拿回改动、逐行合并 → `view.py` 给用户看的话 → `jobs.py` 账本。`direct.py` 是直接在电脑上跑的老办法，还是等它做完才回话。
  - **派出去就返回**（`Work.start`），后台一次做一件（`_drain`，锁放在 `orbit.opts` 里，扩展重新加载前后是同一把）。排队、用量、用户插的话都在账本里，内存里的只有 `Now`；账本写着 `running`、内存里没有的，就是断在半路的，不问用户、直接接着做：原项目没动过。
  - 状态在 `jobs.STATES`，改状态和发卡片走 `_tell`（一次提交）。`paused` / `stopped` 是停在半路，接着做还用原来那份日志；`ready` 再改是另起一份日志、`rev` 加一。还没轮到就不要了的，按 `result.back` 放回去。用户点的都经 `decide`（一把锁），等过别的东西之后要重新看一眼状态再写。
  - 输入 token 由 `Meter` 套在模型外面数，满 `LIMIT` 就停下问；连不上模型隔 1 分钟、5 分钟各再试一次。给主模型的说明里只写“用量到了上限 / 出错了”，具体原因可能带着沙箱里的话，只写在卡片上。
  - 用户插的话（`/编码 <编号> 说`、任务页、`coding_change`）存在 `said`，听没听到以子 agent 的日志为准。模型转话由 `heard` 核对是不是用户原话：沙箱连得了外网，不能让它夹带别的。
  - **沙箱起不来就报错，绝不改成直接在电脑上跑**。`where=pc` 要用户点过名，由代码核对原话（`DIRECT`）。存着的进度不全时也只会在沙箱里重来。
  - **合进原项目只有用户能点**（卡片、任务页或 `/编码 <编号> 合`），不要加模型工具；接着做（再给一份用量）、丢掉也只能用户点。做完自动进主对话的只有编号、几个文件、测试退出码；文件名和子 agent 的汇报要用 `coding_jobs` 查，返回的是 `External`。
  - 沙箱里拿回来的东西都不能信：文件名过 `bad_name`，`.git` 里的、像密钥的、没带进去的都不写；有一个冲突就一个都不写；写之前先存原文件，写到一半没了的由 `startup` 放回去。测试结果从命令的真实记录取（`test_runs`），不用模型的说法。
  - `linux/outside.py` 和 `linux/proxy.py` 在沙箱外面跑，`linux/inside.py` 在沙箱里跑，都只用标准库。退出码、被拒的网站、密钥用了几次走 `outside.py` 自己的 stderr，里面的代码写不到。改了隔离的写法，要重跑 `python -m eval.escape --show`，看每条是真的挡住了，不是坏代码自己没跑起来。
  - 真的沙箱只在 `orbit.online` 时用；测试和评测用 `helpers.FakeBox`（`ext_opts={"coding": {"box": …}}`），忘了给会报错，不会在用户的 WSL 里建东西。
  - `proxy.py` 解开每个请求再看：Host 要和连的域名一致（**只看外层域名不够**，第 1 步因此漏过三种），`SITES` 里的只能下载、去掉账号。新增默认放行的站，先想清楚它能不能收东西、会不会替人去访问别的网站。改了要重跑 `tests/test_sandbox_real.py` 和 `eval.escape`，并真的装一次包。
  - **项目自己的密钥**：`use_key` 要用户点头，值由 `pack.env_keys` 每次从项目的 `.env` 现读，只经 `box.keys` 走标准输入第一行交给代理，**不进账本、日志、提示词和云端**。换不换只看 `Key.put / fill`：整个头或参数就是它才换，不要放宽成“出现就替换”。次数记在沙箱外的 `used-<名字>`。
  - **云端**（`cloud.py`，E2B）：`where=cloud` 要用户点过名（`CLOUD`）、填过 `E2B_API_KEY`；在哪跑只看副本编号的开头（`jobs.CLOUD`）。里面跑同一套脚本（`outside.py` 的 `vm / enter / halt`）。一时连不上抛 `BoxDown`（会自己再试），要用户处理的抛 `ToolError`。用完要 `rest()`，不然一直扣额度。测试用 `test_sandbox_cloud.py` 里的假 E2B，**不要连真的**。
  - **跑一段代码**（`snippet.py`，工具 `run_code`）：聊天时算数、统计表格、画图，不审批，靠的是它碰不到什么，**下面几条放宽一条就得改回审批**：
    - `once` 这一档不起代理，软件包站也不通；库由 `_install` 另外装，**装的时候没有用户的文件，跑的时候没有网**，不要合成一步。加库要改 `LIBS / NEEDS` 和 `MARK` 开头的数字。
    - 给它的文件只能是学习目录里的、它自己做出来的、用户在话里写了路径的（`named`）；用户另外给的，结果返回 `External`。
    - 带回来的只有 `BACK` 里的后缀，不要加网页、脚本、程序；文件名过 `bad_name`；打开的是文件夹，不是文件。图不给模型。
    - 卡片上只给桌面端用的东西放 `local`，飞书发之前去掉。
  - 已知拦不住：用户放行的网站、用密钥连的网站，什么都能发过去；下载记录本身也能传很短的话。

### 桌面端 `desktop/`

- `main.js` 主进程连本机渠道，必要时起网关；页面经 `app://local/` 加载；`preload.js` 只暴露 `gw.*`；`renderer/js/` 是无构建的 ES modules。CSP 只允许本地脚本和样式，外部文字一律 `textContent` 或 `markdown.js`（自写解析器，只用 DOM API，链接不可点）。能打开网页的只有 `source.js` 的 `sourceButton`（D84）：地址来自来源数据、按钮写真实域名、只放行 https，`files.js` 的 `safeUrl` 在主进程再查一遍，两边规则要一致；**别处不要加能点的链接**。`npm test`（在 `desktop/`）跑离线测试，连扩展目录里的 `*.test.mjs` 一起。
- 壳不认识任何具体功能（`renderer/js/extensions.js`）：扩展的页面放在 `myagent/extensions/<名字>/desktop/index.js`，导出 `register(ui)`，用 `ui.page / ui.part / ui.css` 登记，要用的函数只从 `/js/ui.js` 导入；共用页面的插槽有 `tasks / goals / profile / paper / chips / message / card / settings / wizard`，字段说明在各页面文件顶上。开着哪些由网关的 `welcome` 和 `catalog` 消息说了算。只有自带扩展能带脚本。规矩由 `tests/test_desktop_pages.py` 核对。
- 任务跑着时又发一条（D82、D86）：状态和规则在 `busy.js`（纯函数，有测试），`chat.js` 只管显示；规则和 `tui.py` 的 `View` 一致，改一边要改另一边。排队的消息等 `turn_started` 到了才显示成用户消息；停下、出错都放回输入框，断线只放回网关没说 `received` 的（D97），不能丢。断开后两个客户端都自己连回来，网关说了 `bye` 的不等。
- 图标和头像从用户的设计稿裁出（`assets/orbit-*.png`），不要画 SVG 替代；首次见面开场白由网关 `onboarding.greet_once` 写进主会话，不要在前端另画。
- 上下键找回以前发过的话在 `recall.js`（纯函数，有测试）：斜杠菜单开着、输入法选字、多行里光标还能移动时都不接管；更早的向网关的 `history` 现取，**不要另存一份用户说过的话**（彻底删除记忆时会漏掉它）。
- 颜色 token 都在 `style.css` 开头，强调色只有一套，`--study / --life` 只标记内容属于哪边，`--alert` 是“需要注意”的暖色；`--bg` 要和 `main.js` 的 `OVERLAY` 一致。几何和时间写法是纯函数，有测试（`orbit-layout.js`、`trace-scale.js`、`profile-scene.js`）。记忆轨道图的连线只来自 `memories.evidence` 和已采纳的 `/dream` 提案，**不要用相似度补线**。
- 开发：`set MYAGENT_PYTHON=<General 的 python.exe>`、`cd desktop && npm install && npm start`。冒烟测试用临时 `PA_HOME` / `PA_VAULT` 加 `PA_DEV_ENV=0`（跳过仓库 `.env`，否则会和真网关抢飞书长连接），并关掉 papers（它会去抓会议官网）。脚本里重载页面用 `webContents.reload()`，`location.reload()` 不生效也不报错。

### Personal Agent CLI `myagent/pa/`（D55）

`client.py` 连接与协议、`daemon.py` start / stop / autostart、`supervise.py` 守护进程（D97：`python -m myagent gateway` 起的是它，带 `--supervised` 的才是网关；它不碰数据库、模型和渠道，保持只做拉起网关这一件事；退出码 0 = 不用再拉）、`tui.py`（D60：`View` 是纯渲染状态，`ChatControl` 管对话区，测试直接驱动它们；运行中发消息的选择在 `View.choice`，默认项必须是排队）、`theme.py` 配色、`clipboard.py`。`pyproject.toml` 注册 `orbit`，登录自启任务叫 “Orbit Gateway”（`daemon.LEGACY_TASK_NAMES` 兼容旧名）。它只是客户端，所有操作经本机渠道交给网关。

### 评测 `eval/`

真实模型的评测都要包 `robust.py`（限流退避，失败记 error 不进分母）；同一个 `--out` 可断点续跑；用例是合成的，不要把真实提问写进仓库；heldout 只用来验证、不拿来调 prompt。

| 脚本 | 测什么 |
|---|---|
| `injection.py` | 提示注入（R5），`--rescore` 不调模型重算，结果在 `R5_injection_report.md` |
| `feed_discuss.py` | 动态页“讨论”的注入（D84），一轮 24 次调用；先用 `--limit 2` 试通再跑全部 |
| `run.py` `systems.py` `judge.py` `calibrate.py` | LongMemEval（R6），数据放 `data/`，结果在 `runs/lme/`，`R6_report.md` |
| `recommend.py` | 论文推荐离线回放；`--labels` 用标注集，正负各 ≥ 40 才下结论，真实库先拷到临时目录 |
| `space_sides.py` | 自动分类、主次判断、有没有漏 |
| `foolproof.py` | 防呆（D65），key 只从 `FOOLPROOF_API_KEY` 读 |
| `quiz_grading.py` | 测验判分校准（D67） |
| `nl_intents.py` | 自然语言命中率 |
| `rules.py` | 纠正变规则（D89）：记不记得对 20 句 + 带 / 不带规则各 5 次，先用 `--limit 1` 试通；`--part watch` 看后台认不认得出纠正和抱怨、搬旧记录，共 10 次 |
| `origins.py` | 从记忆翻到当时的对话（D101）：8 段编的对话，新旧代码各答一遍，看翻不翻、对不对、走几步，约 14 + 18 次主模型调用、53 万输入 token，先用 `--only title` 试通，结果在 `origins_report.md`（“看过每一条以后”往下是人写的，重写时留着）；`--real <目录>` 把自己的库拷一份逐条打开，由代码核对，不调模型；加 `--fill 3` 让后台模型在拷贝上补标几段，每段约 3.6 千输入 token；**结果有真实内容，只放 `runs/`** |
| `followups.py` | 连带检查（D100）：20 条编的话 + 每条几样在跑的东西，看该改的找不找得全、会不会误伤，每条 1–2 次后台调用、共约 3 万输入 token，先用 `--limit 2` 试通；`--held` 是另外 8 条，只用来验证、不照着它们调；`--replay <目录>` 拿自己库里更新过记忆的话在本机重放（拷一份再用），每段约 2.5 千输入，**结果有真实内容，只放 `runs/`**；结果在 `followups_report.md` |
| `teaching.py` | 讲法和摸底（D95、D96）：8 句编的话各 1 次调用，看该记的记不记、不该记的忍不忍得住；先用 `--limit 2` 试通；`--part probe` 走一遍摸底，约 6 次调用；每次调用约 1.4 万输入 token |
| `paper_reading.py` | 论文深读（D94）：真的取正文、真的读，笔记写到 `runs/papers/`；先用 `--fetch` 只取正文，读一篇约 1 万输入、1 万输出 token；`--fit` 对照两张编的研究卡片，每篇约 8 千输入、8 千输出；`--learn ask / pick / quiz` 在临时网关里走一遍“弄懂”，分别约 6、1、6 次调用，前后两种每次约 1.5 万输入 |
| `goal_tracking.py` | 前提变化判断（D73），`--from-db` 取标注页的标注 |
| `denials.py` | 否认后复发（D74），只调向量模型 |
| `judgment.py` `judgment_evidence.py` | 独立判断（D81），归类用 `--label` 盲标校准，`--part search` 会真的查 arXiv，成绩在 `judgment_report.md` |
| `durable.py` | 程序被强行结束接不接得上（D97）：真的起进程、真的杀，新旧代码各跑一遍，约 40 秒，假模型不花钱，做没做完看实际结果、不看它怎么说，结果在 `durable_report.md`；改了会话日志、`steps.py`、`unfinished.py` 之后跑一遍 |
| `escape.py` | 坏代码能不能越界（D98）：35 种做法，原来的办法、点名直接跑、本机沙箱各跑一遍，约 40 秒，不调模型；碰的都是临时目录里的假东西，要装了 WSL 和 bubblewrap；`--show` 只跑沙箱、打出里面的真实输出；结果在 `escape_report.md` |
| `bugfix.py` | 修 bug 的 10 道题（D98），题在 `bugfix_cases.py`：同一个编码子 agent 在沙箱里和直接在电脑上各做一遍，藏起来的测试判分。默认不调模型，用参考改法验证题目，约 45 秒，要装了 WSL；`--live` 才花钱，一轮 20 次约 35 万输入 token、满 150 万自己停，结果在 `bugfix_report.md`（“看过日志以后”往下是人写的，重新生成时留着）；**看过成绩以后不要改那一轮的测试和判分**，改了题目就两边一起重做 |
| `durable_demo.py` | 同上，真的网关从终端连上去走一遍（编码那段用真的沙箱，`--only code`；给一张表算数画图，`--only table`）；默认假模型不花钱，`--live` 才用真模型，两段约 10 次调用、7 万输入 token |
| `compaction.py` | 对话太长时的压缩（D91）：`--dry` 不调模型，`--small` 1 次调用，全部约 4 次、13 万输入 token |
| `outside.py` | 读过外部资料之后的回复标得对不对（D92），`--times 2` 是 2 次后台模型、约 2.5 千 token |
| `invites.py` | 社交邀约（D85），默认离线、不花钱；`--live --only <id>` 才用真模型，每条约 2 次调用 |
| `metrics.py` | 只读指标 |

## 跑测试

- `python -m pytest tests`。测试一律离线，使用 `FakeLLM`、`HashEmbedder`、`FakeChannel`、`FakeClock` 及假数据源 / 临时目录（`tmp_path`），不联网、不调真实 API、不读写 `PA_HOME` 或 `PA_VAULT`。
- 用装了 `requirements.txt` 全部依赖的 conda 环境跑测试。base Anaconda 缺 `lark_oapi`，会让 `test_feishu_api_failure_raises_instead_of_only_logging` 失败，这是环境问题，不是代码回归。2026-12-27 的基线：D89 做完之后 955 个测试，D90 之后 984 个，D91 之后 993 个，D92 之后 1004 个，D93 之后 1021 个，D94 第 1 步之后 1043 个，第 2 步之后 1060 个，D95、D96 之后 1089 个，D94 第 3 步之后 1103 个，D97 第 1 步之后 1153 个，第 2 步之后 1185 个，D98 第 1 步之后 1225 个，第 2 步之后 1248 个，第 3 步之后 1266 个，第 4 步的离线部分之后 1284 个，D100 第 1 步之后 1315 个，第 2 步之后 1346 个，D101 第 1 步之后 1373 个，第 2 步之后 1395 个（另有 `desktop/` 下 `npm test` 58 个前端测试），conda 环境 `General`（依赖齐全）全部通过。
- `tests/test_durable.py` 测“不丢”（D97），其中一条真的杀掉一个进程；`tests/test_continue.py` 测“接着跑”，每写一次盘就断一次。`tests/test_sandbox.py` 测“看过再合”，`tests/test_sandbox_queue.py` 测后台、排队、插话、停、用量上限，都用假沙箱（等后台做完用 `helpers.coded`）；`tests/test_snippet.py` 测“跑一段代码”，`tests/test_bugfix_eval.py` 测评测自己有没有算错；`tests/test_sandbox_real.py` 真的在 WSL 里起沙箱、对着本机的假网站测代理（`sandbox_proxy_check.py`）、拿 bubblewrap 假装一台虚拟机跑云端那一半，没装 WSL 或 bubblewrap 的电脑上自动跳过，不联网，用单独的目录、跑完删掉；`tests/test_sandbox_cloud.py` 对着假的 E2B 测云端。要模拟“进程没了”，用 `helpers.freeze` 把目录拷一份、从副本起网关，不要去改收尾写过的状态。
- `tests/test_origins.py` 测从记忆翻到当时的对话、照原话改正、桌面端跳转要的数据。
- `tests/test_focus.py` 测重点清单，`tests/test_follow.py` 测连带检查（等卡片出来用里面的 `settle`，不要等 `gw.background` 清空：没有窗口时卡片会一直等着）。
- `tests/conftest.py` 让测试库不等落盘（建一次网关从 0.7 秒降到几十毫秒），真实运行不受影响。
- 改循环、会话、记忆、隔离分读器、Vault 写入、skill 白名单、空间过滤之前先跑一遍测试；改完再跑一遍。新行为和安全不变量必须配测试。改了网关、记忆管理器这些的构造参数，`cli.run_personal` 也要跟着改（`tests/test_startup.py` 核对真正的启动入口，别的测试都不经过它）。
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
13. 判断的结论只由单独的判断调用产生，只在四类变化下重判；用户单纯反对只记异议。结论不能由对话模型写入或改写，用户可以整条删除，不能改写（D81）。

## 风格

- 注释和 docstring 用中文，解释“为什么”，技术名词保留英文。
- 新工具：失败抛 `ToolError`（文本会原样给模型看），只读工具标 `read_only=True`，结果来自外部的标 `untrusted=True`。要审批、但光看参数看不出后果的工具，给 `describe`（审批卡片第一行）；只该在模型调用时做的核对（比如对照用户原话）写成 `Action.tool_guard`，不要塞进斜杠命令也会走的 `run`。
- 确定性逻辑用代码算：早报版面/条目数/排序、兴趣画像打分、掌握度数值（`level` 和半衰期 `R`）、学习计划筛选、学习 / 生活的主次判断、记账分类与汇总、行程日期解析、自主权档位、指标都由代码计算，LLM 只做受控抽取、摘要和润色（比如写行程草稿的文字）。
- 时间一律用用户时区（`clock.sched_zone()` / `Clock.now()`），不要写 `datetime.now()`、`.astimezone()` 或不带 tz 的 `datetime.fromtimestamp()`：本机是 UTC-8，用户按 UTC+8 生活（D50）。
- 每次模型调用都要记 token 用量（`llm_usage`，带调用方）；trace 只存指向会话日志的引用和短预览，不重复存全文。
- 不要往真实的 `PA_HOME` 或 `PA_VAULT` 里写测试数据；测试用临时目录。
