<p align="center"><img src="desktop/renderer/assets/orbit-icon.png" width="96" alt="Orbit"></p>

<h1 align="center">Orbit</h1>

<p align="center"><i>Keep your focus. I’ll keep the orbit.</i></p>

Orbit 是一个本地优先、单用户的个人助理：把需要长期跟进的研究或生活事务交给它，它在授权范围内安静运转、沉淀脉络，只在真正需要你做取舍的时候提醒你。它建在一个自己实现的 coding agent 内核（`myagent/`）之上，外面加了常驻网关、长期记忆、定时早报、知识库和桌面应用。

> 这是个人项目，主要在 Windows 10 + Python 3.11 下开发和测试。文中的 D 编号是内部设计决策的编号。

## 能做什么

- **长期记忆**：按“核心块 / 事实 / 事件 / 归纳”四层存在本地 SQLite 里，只从用户原话里抽取，改和删都是软操作，可以导出。它既是学习助理也是生活助理，但只有一个对话：每条记忆后台自动标成学习 / 生活 / 通用，每句话由代码判断以哪边为主、另一边只带很相关的一两条，画像也跟着分学习和生活两面；分错了可以手动改，下一句话就生效。桌面端有记忆页：轨道图把四层记忆画成四条环带，点一条就能看到它的依据；每条事实附你当时的原话、最近被哪次对话参考过，可以改写、停用、忘掉；它对你的推断说“不对”之后，换个说法也不会再写进来。对话里每条回复都写着参考了几条记忆、学习和生活各几条，可以展开看。
- **每日节奏**：早上一条早报（顶会论文池、RSS、邮件里的截止日、日程、今日复习），晚上一条打卡。发不发、发几条由代码决定，不让模型决定。
- **学习**：把概念写成知识点（spot）、把经验写成 playbook，存进兼容 Obsidian 的知识库；按掌握度和遗忘曲线安排复习，支持测验和误解追踪。说一句“一天学完 Redis，到实习面试程度”，它会排出按顺序学的步骤，库里没有的也能直接学、直接测，学会再存成笔记。
- **目标与决定**：把一件需要长期跟进的事交给它，而不是一条指令。科研跟踪目标每周对照研究卡片和你记下的决定（结论、理由、前提）查一轮论文，重合或动到前提时才打扰你，附原文依据和两个可选方案；学习目标按剩余天数把学习路径分摊进早报，全部达标后用一道迁移题验收。每个目标有自己的自主档位，桌面端有单独的目标页。
- **我的画像**：桌面端一页看全学习和生活：核心画像拼成一段话，点开看原文和谁能用；每个知识点能做到哪一步、现在还记得多少、哪处误解还没改掉；接了日历的话还能看到这几天晚上的空档。只读，不会推测你没说过的事。
- **生活与差旅**：手动记账（规则分类、月度汇总、预算）；差旅只做行程规划，查 12306 余票、天气、地图 POI 这类只读数据，出预览给用户确认。
- **多个入口，同一个会话**：桌面应用（Electron）、终端 TUI（`orbit`）、飞书机器人（可选）。
- **可衡量**：每次模型调用记 token 用量，trace 可回放，`/inspect` 指标页，`eval/` 下有几套离线评测。

## 安全设计

这个项目把“agent 会读到不可信的外部内容”当成默认前提：

- **隔离分读**：邮件、RSS、论文原文只交给一个没有工具的模型去读，有工具的 agent 只能看到固定字段、限过长的 JSON 摘要。链接、域名由代码隐去。
- **审批与自主权**：只读工具和可撤销的写操作自动执行，其他写操作要审批。全局权限模式（标准 / 每步都问 / 只读）只能由用户切换，而且只能比默认更严。
- **写入边界**：agent 只写知识库的五个目录；用户手写的笔记只读；用户改过的文件 agent 只能提议修改。
- **记忆写入过滤**：密钥、证件号和用户配置的敏感词会被硬拦截，进不了记忆。
- **没有对外动作的能力**：不下单、不支付、不发邮件、不对外发消息。

完整的不变量列表见 [AGENTS.md](AGENTS.md#必须保持的不变量)。注入评测的结果和局限见 [eval/R5_injection_report.md](eval/R5_injection_report.md)。

## 架构

```
 桌面应用 (Electron) ─┐
 终端 TUI (orbit)    ─┼─ 本机渠道 127.0.0.1 + token ─┐
 飞书机器人（可选）   ─── WebSocket 长连接 ─────────┴─▶ 网关 gateway（唯一负责调度、跑 agent、写库的进程）
                                                        ├─ agent 内核：工具循环 + 钩子（before_tool / after_tool …）
                                                        ├─ 记忆：SQLite + 向量检索，分学习 / 生活主次
                                                        ├─ 定时任务：早报 / 晚间 / 用户提醒
                                                        └─ 知识库：Markdown 文件（兼容 Obsidian）
```

内核（`myagent/*.py`）不依赖 personal 层；personal 层只通过钩子和工具挂上去。

## 安装

需要 Python 3.11+。用 conda 或 venv 都可以：

```bash
pip install -r requirements.txt
pip install -e .
```

`pip install -e .` 会注册 `orbit` 命令。

桌面应用另外需要 Node.js（18+）：

```bash
cd desktop
npm install
```

## 配置

需要两个兼容 OpenAI 接口的模型：一个对话模型，一个 embedding 模型（记忆检索用）。

**推荐做法**：直接启动桌面应用，首启向导会带你选厂商、填 Key、选模型，配置写进 `PA_HOME/.env`（默认 `~/.myagent-personal/.env`）。

**手动配置**：复制 [.env.example](.env.example) 为仓库根目录的 `.env`，取消注释并填上需要的键。读取优先级是：进程环境变量 > 仓库 `.env` > `PA_HOME/.env`。

`.env` 已在 `.gitignore` 里，不要提交。

## 运行

```bash
orbit start
```

```bash
orbit
```

`orbit start` 在后台启动网关，`orbit` 打开终端界面。其他子命令：`orbit stop`、`orbit status`、`orbit ask "……"`、`orbit autostart on`。

桌面应用：

```bash
cd desktop
npm start
```

如果网关要用某个特定的 Python 环境，先设环境变量 `MYAGENT_PYTHON` 指向那个环境的 `python.exe`。

常用斜杠命令：`/help`、`/remind`、`/task`、`/autonomy`、`/memory export`、`/inspect`。也可以直接用自然语言说，大部分操作都能识别。

## 测试

```bash
python -m pytest tests
```

```bash
cd desktop
npm test
```

测试全部离线，使用假模型、假渠道、假时钟和临时目录，不联网，也不读写真实的 `PA_HOME`。

## 评测

`eval/` 下的评测会调用真实模型，需要自己配 Key：

| 评测 | 内容 | 报告 |
|---|---|---|
| `injection.py` | 提示注入：dev / heldout 两组用例，确定性打分 | [R5_injection_report.md](eval/R5_injection_report.md) |
| `run.py` + `judge.py` | LongMemEval 长期记忆（数据集需自行下载到 `data/`） | [R6_report.md](eval/R6_report.md) |
| `space_sides.py` | 学习 / 生活自动分类、主次判断、该想起的有没有漏 | 同上 |
| `foolproof.py` | 防呆：越权、误操作、敏感信息 | — |
| `quiz_grading.py` | 测验判分与人工标注的一致率 | — |
| `nl_intents.py` | 自然语言命令的命中率 | — |
| `goal_tracking.py` | 科研跟踪：前提变化判断（20 条合成用例）+ 用户标注论文的告警查准查全（`--from-db` 取桌面端标注页的标注） | — |
| `denials.py` | 否认后复发：同义改写挡住率 / 相关但不同的误挡率，扫阈值（只调向量模型） | — |
| `recommend.py --labels` | 论文推荐：在桌面端“论文标注”页的标注集上比五种排序（含 D63 前的旧公式），AUC + 区间，正负各 ≥ 40 才下结论 | — |

## 目录

| 路径 | 内容 |
|---|---|
| `myagent/` | agent 内核：循环、模型客户端、工具、会话日志、上下文压缩 |
| `myagent/personal/` | 网关、渠道、记忆、审批与自主权、设置、提醒、任务、目标（科研跟踪 / 学习目标） |
| `myagent/personal/daily/` | 早报、论文池、隔离分读器、晚间打卡 |
| `myagent/personal/vault/` | 知识库：spot、掌握度、复习、测验、学习路径 |
| `myagent/personal/life/` | 记账、差旅规划 |
| `myagent/pa/` | `orbit` 命令行与 TUI |
| `desktop/` | Electron 桌面应用（无构建步骤的 ES modules） |
| `eval/` | 评测脚本与用例 |
| `tests/` | 离线测试 |

## 文档

- [AGENTS.md](AGENTS.md)：给 coding agent 的仓库说明：结构、不变量、风格约定。

## 许可证

[MIT](LICENSE)。
