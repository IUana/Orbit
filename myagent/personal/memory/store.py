"""记忆存储：一个 SQLite 文件。

- memories：facts / episodes / reflections 三层共用一张表，kind 区分。
  “改”和“删”都是软操作：旧行写上 valid_to（UPDATE 还会写 superseded_by），原文留着，
  所以“我以前用什么”这类问题还能答，误改也能追查。
- memory_events：每一次 ADD / UPDATE / DELETE / NOOP / 核心记忆编辑都记一行，/inspect 的时间线就来自这里。
- memories_fts：FTS5 全文索引，存分好词的文本（中文靠 jieba 或二元组切分），给混合检索加关键词信号。
"""
import json
import sqlite3
import urllib.parse
from pathlib import Path

import numpy as np

from .db import Db
from .scope import DEFAULT_SPACE
from .text import fts_query, tokenize
from .write_filter import SENSITIVE_REASONS, describe_reason, make_write_guard, redact_for_log

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK(kind IN ('fact', 'episode', 'reflection')),
  text TEXT NOT NULL,
  importance REAL NOT NULL DEFAULT 5,
  created_at REAL NOT NULL,
  last_access REAL NOT NULL,              -- D88 起不再用：新近度改看 valid_from
  valid_from REAL NOT NULL,
  valid_to REAL,
  superseded_by INTEGER,
  source TEXT NOT NULL DEFAULT '{}',
  evidence TEXT NOT NULL DEFAULT '[]',
  embedding BLOB
);
CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind, valid_to);
CREATE TABLE IF NOT EXISTS memory_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, op TEXT NOT NULL, memory_id INTEGER,
  old_text TEXT, new_text TEXT, actor TEXT NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS core_blocks(
  label TEXT PRIMARY KEY, value TEXT NOT NULL, limit_chars INTEGER NOT NULL,
  description TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recalls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, query TEXT NOT NULL, results TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS emb_cache(key TEXT PRIMARY KEY, vec BLOB NOT NULL);
-- D74 ⑥ 用户否认过的推断：文本 + 单位向量，归纳和 /dream 产出相似的结论时由代码挡掉（memory/denials.py）
CREATE TABLE IF NOT EXISTS memory_denials(
  id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id INTEGER, text TEXT NOT NULL, embedding BLOB NOT NULL,
  space TEXT, reason TEXT, created_at REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0
);
-- D89 用户定的规矩：怎么做 + 哪种场合 + 用户原话；words 是由代码执行的屏蔽词（personal/rules.py）
CREATE TABLE IF NOT EXISTS user_rules(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, occasion TEXT NOT NULL,
  words TEXT NOT NULL DEFAULT '[]', quote TEXT NOT NULL, session TEXT,
  created_at REAL NOT NULL, valid_to REAL, superseded_by INTEGER
);
-- 规则没守住的记录：by 是代码查出的还是用户指出的；at 是那一轮用户那句话的时间；settled = 已经拿去和用户商量过（personal/rule_watch.py）
CREATE TABLE IF NOT EXISTS rule_breaks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id INTEGER NOT NULL, by TEXT NOT NULL CHECK(by IN ('code','user')),
  ts REAL NOT NULL, session TEXT, at REAL NOT NULL, what TEXT, quote TEXT, settled INTEGER NOT NULL DEFAULT 0
);
-- 没说“以后”的纠正：seen 是每次的 {session, quote, ts}，换了对话又说一次才问用户要不要记成规则
CREATE TABLE IF NOT EXISTS rule_hints(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, occasion TEXT NOT NULL, seen TEXT NOT NULL DEFAULT '[]',
  state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','asked','yes','no')), created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- 第二阶段：Vault 索引（W4）
CREATE TABLE IF NOT EXISTS notes(
  path TEXT PRIMARY KEY, note_id TEXT UNIQUE,
  kind TEXT CHECK(kind IN ('spot','paper','playbook','moc','research','human')),
  title TEXT, hash TEXT, agent_hash TEXT, mtime REAL,
  owner TEXT CHECK(owner IN ('agent','human'))
);
CREATE TABLE IF NOT EXISTS links(src_id TEXT, dst_title TEXT, dst_id TEXT);

-- 第二阶段：Spot 与掌握度（W4）
CREATE TABLE IF NOT EXISTS spots(
  id TEXT PRIMARY KEY, title TEXT, path TEXT,
  level INTEGER DEFAULT 0, half_life_days REAL DEFAULT 1.0,
  last_review REAL, due REAL, last_seen REAL,
  lapses INTEGER DEFAULT 0, importance REAL DEFAULT 0.0, created_at REAL
);
CREATE TABLE IF NOT EXISTS mastery_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, spot_id TEXT,
  kind TEXT CHECK(kind IN ('raw','review','note','exposure')),
  grade TEXT CHECK(grade IN ('again','hard','good','easy','none')),
  level_evidence INTEGER, quote TEXT, source TEXT
);
CREATE TABLE IF NOT EXISTS questions(
  id TEXT PRIMARY KEY, spot_id TEXT, text TEXT,
  status TEXT CHECK(status IN ('open','resolved','closed')),
  created_at REAL, touched_at REAL, snooze_until REAL
);

-- 第二阶段：Playbook 与 Skill（W5-W6）
CREATE TABLE IF NOT EXISTS playbooks(
  id TEXT PRIMARY KEY, path TEXT, title TEXT,
  uses INTEGER DEFAULT 0, helpful INTEGER DEFAULT 0,
  status TEXT CHECK(status IN ('draft','active','promoted','retired'))
);
CREATE TABLE IF NOT EXISTS skills(
  name TEXT PRIMARY KEY, path TEXT, playbook_id TEXT,
  tools_json TEXT, version INTEGER DEFAULT 1,
  status TEXT CHECK(status IN ('proposed','active','disabled')), approved_at REAL
);
CREATE TABLE IF NOT EXISTS skill_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, skill TEXT, ts REAL,
  ok INTEGER, steps INTEGER, error TEXT, session TEXT
);

-- 第二阶段：Daily 情报、反馈与提醒（W2-W3）
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT CHECK(source IN ('arxiv','venue','x','podcast','blog','rss','mail','cal')),
  ext_id TEXT, url TEXT, title TEXT, published REAL,
  quarantined_json TEXT, fetched_at REAL,
  UNIQUE(source, ext_id)
);
CREATE TABLE IF NOT EXISTS briefs(
  date TEXT, kind TEXT CHECK(kind IN ('morning','evening')),
  items_json TEXT, text TEXT, sent_at REAL,
  PRIMARY KEY(date, kind)
);
CREATE TABLE IF NOT EXISTS feedback(
  item_id INTEGER, ts REAL,
  action TEXT CHECK(action IN ('not_interested','to_read','deep_read','useful','useless'))
);
CREATE TABLE IF NOT EXISTS reading_queue(
  item_id INTEGER PRIMARY KEY, added_at REAL,
  status TEXT CHECK(status IN ('queued','reading','done','dropped')), note_path TEXT
);
CREATE TABLE IF NOT EXISTS source_weights(source_key TEXT PRIMARY KEY, weight REAL DEFAULT 1.0);
CREATE TABLE IF NOT EXISTS reminders(id TEXT PRIMARY KEY, text TEXT, due_at REAL, origin TEXT, status TEXT);

-- D63 顶会论文池：官网列表经关键词门槛进池；只有被选中推送的那几篇才进 items、过隔离分读器
CREATE TABLE IF NOT EXISTS venue_papers(
  key TEXT PRIMARY KEY, venue TEXT, year INTEGER, track TEXT,
  title TEXT, norm_title TEXT, url TEXT, abstract TEXT, authors TEXT,
  first_seen REAL, pushed_day TEXT, slot TEXT, push_rank INTEGER, item_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_venue_papers_norm ON venue_papers(norm_title);
CREATE TABLE IF NOT EXISTS venue_editions(
  id TEXT PRIMARY KEY, venue TEXT, year INTEGER, url TEXT, parser TEXT,
  fetched_at REAL, n_listed INTEGER, n_matched INTEGER, status TEXT
);

-- 第三阶段 R2：每次模型调用的 token 用量（D45）。caller 区分前台 / 后台 / 隔离分读器 / 评测裁判
CREATE TABLE IF NOT EXISTS llm_usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
  caller TEXT NOT NULL CHECK(caller IN ('main','bg','quarantine','judge')),
  model TEXT, kind TEXT, prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
  estimated INTEGER NOT NULL DEFAULT 0, trace_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts);
CREATE INDEX IF NOT EXISTS idx_llm_usage_trace ON llm_usage(trace_id);

-- 第三阶段 R3：任务账本（D41）。trip（R4）、path（D66 学习路径）、goal（D73 目标，可暂停）；TTL 到期不删，晚间询问
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('trip','path','goal')),
  space TEXT NOT NULL DEFAULT 'study', goal TEXT NOT NULL, deadline REAL,
  constraints_json TEXT NOT NULL DEFAULT '{}', steps_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL CHECK(status IN ('draft','active','paused','done','closed')),
  artifacts_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL
);

-- D73 决策记忆：结论 + 理由 + 前提，各自带用户原话。不放进 memories：前提要按条匹配新证据，memories.kind 的 CHECK 也改不动。
-- 改和删照样是软操作（不变量 4）：取代 = valid_to + superseded_by，撤回 = valid_to + status='retracted'
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  space TEXT NOT NULL DEFAULT 'study',
  conclusion TEXT NOT NULL,
  reasons_json TEXT NOT NULL DEFAULT '[]',
  premises_json TEXT NOT NULL DEFAULT '[]',
  goal_id TEXT,
  status TEXT NOT NULL CHECK(status IN ('active','review','superseded','retracted')),
  review_at REAL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  valid_to REAL, superseded_by INTEGER,
  source TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status, space);

-- D81 判断账本：Orbit 自己的看法，和用户的决定、关于用户的记忆分开。同一件事（topic = 第一版的 id）每次重判加一版，
-- 旧版 valid_to + superseded_by 保留；只有用户能整条删除（物理删）。body_json 是校验过的判断内容（条件、标准、依据、正反理由、预测），
-- change_json 是这一版因为什么重判（类别 + 用户原话 + 前后结论），vec 是问题的向量，用来认出“又问到这件事”
CREATE TABLE IF NOT EXISTS judgments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, topic INTEGER NOT NULL, version INTEGER NOT NULL,
  category TEXT NOT NULL CHECK(category IN ('research','project')),
  question TEXT NOT NULL, action TEXT NOT NULL,
  verdict TEXT NOT NULL CHECK(verdict IN ('as_is','modify','no','unsure')), summary TEXT NOT NULL,
  confidence TEXT NOT NULL CHECK(confidence IN ('low','mid','high')),
  body_json TEXT NOT NULL, change_json TEXT, vec BLOB,
  created_at REAL NOT NULL, valid_to REAL, superseded_by INTEGER, source TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_judgments_topic ON judgments(topic, valid_to);
CREATE TABLE IF NOT EXISTS judgment_objections(
  id INTEGER PRIMARY KEY AUTOINCREMENT, topic INTEGER NOT NULL, judgment_id INTEGER NOT NULL, quote TEXT NOT NULL, at REAL NOT NULL
);
-- 判断时写下的预测（J5）：到期问用户，对错只由用户标；没到期就被重判的作废。asked = 在晚间问过几次
CREATE TABLE IF NOT EXISTS judgment_predictions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, topic INTEGER NOT NULL, judgment_id INTEGER NOT NULL, text TEXT NOT NULL, due TEXT NOT NULL,
  asked INTEGER NOT NULL DEFAULT 0, result TEXT CHECK(result IN ('right','wrong','unclear','void')), marked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_judgment_predictions_topic ON judgment_predictions(topic, due);
-- 哪一轮回复下面附过结论：这一行是代码加的，不在会话日志里，历史页靠它补回来
CREATE TABLE IF NOT EXISTS judgment_refs(
  session TEXT NOT NULL, turn INTEGER NOT NULL, topic INTEGER NOT NULL, judgment_id INTEGER NOT NULL, note TEXT NOT NULL,
  at REAL NOT NULL, PRIMARY KEY(session, turn)
);

-- D73 ② 科研跟踪：每个目标看过的论文（粗筛没选上的也记，下周不再重复看）、告警、每轮运行记录。
-- 标题 / 摘要只给代码（关键词、向量、依据核对）和隔离分读器用；relation / evidence / note / options / premises
-- 是隔离分读器的输出，已由代码限长、隐去链接和标识符、核对过依据确实出自摘要原文
CREATE TABLE IF NOT EXISTS goal_papers(
  goal_id TEXT NOT NULL, key TEXT NOT NULL, source TEXT NOT NULL CHECK(source IN ('venue','arxiv')),
  title TEXT, url TEXT, abstract TEXT, published REAL, seen_at REAL NOT NULL, run_id INTEGER,
  stage TEXT NOT NULL CHECK(stage IN ('skipped','judged','failed')), coarse REAL,
  relation TEXT, evidence TEXT, note TEXT, options_json TEXT NOT NULL DEFAULT '[]',
  premises_json TEXT NOT NULL DEFAULT '[]', written INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(goal_id, key)
);
CREATE TABLE IF NOT EXISTS goal_alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, paper_key TEXT,
  kind TEXT NOT NULL CHECK(kind IN ('overlap','method','premise')), text TEXT NOT NULL, created_at REAL NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','sent','briefed')), delivered_at REAL
);
CREATE TABLE IF NOT EXISTS goal_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, trigger TEXT, started_at REAL NOT NULL,
  finished_at REAL, candidates INTEGER NOT NULL DEFAULT 0, judged INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0, alerts INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
  status TEXT, error TEXT, digest TEXT, briefed_at REAL
);

-- D74 A3 论文标注：只给评测用，不进推荐画像（排序永远读不到这两张表）。origin 记这篇是怎么抽到的
-- （random / pool:<排序方式>），界面不显示；goal 标注导出成 G2 评测集
CREATE TABLE IF NOT EXISTS paper_labels(
  key TEXT PRIMARY KEY, interest TEXT NOT NULL CHECK(interest IN ('yes','no','skip')),
  origin TEXT NOT NULL, batch TEXT, ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_goal_labels(
  key TEXT NOT NULL, goal_id TEXT NOT NULL, label TEXT NOT NULL CHECK(label IN ('alert','digest','unrelated')),
  ts REAL NOT NULL, PRIMARY KEY(key, goal_id)
);

-- 第三阶段 R3：记账（D39）。账目不是记忆：不进 facts 抽取，undo 直接删最近一笔
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, amount REAL NOT NULL,
  currency TEXT NOT NULL DEFAULT 'CNY', category TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  space TEXT NOT NULL DEFAULT 'life', trip_id TEXT, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_ts ON ledger(ts);
CREATE TABLE IF NOT EXISTS budgets(month TEXT NOT NULL, category TEXT NOT NULL, cap REAL NOT NULL,
  PRIMARY KEY(month, category));

-- C2：用户要求的提醒 / 定时任务的投递记录（D56）。一次性任务触发后会从 cron.json 删掉，
-- 这里留下“排过什么、发没发出去”，agent 和 /remind 都查得到。和邮件截止日的 reminders 候选池不是一回事
CREATE TABLE IF NOT EXISTS reminder_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, name TEXT NOT NULL,
  handler TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', due_at REAL,
  status TEXT NOT NULL CHECK(status IN ('scheduled','sending','sent','failed','skipped','cancelled')),
  created_at REAL NOT NULL, sent_at REAL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
  reported INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reminder_log_job ON reminder_log(job_id, status);

-- 学习助理（D66 / D68）：先修边与误解。src 依赖 dst；curated 由 scan_vault 从 frontmatter requires 重建，
-- model_inferred 只存库，用户确认路径后才写进 frontmatter
CREATE TABLE IF NOT EXISTS prereqs(
  src_id TEXT NOT NULL, dst_id TEXT, dst_title TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('curated','model_inferred')),
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','proposed','rejected')),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prereqs_src ON prereqs(src_id, source);
CREATE TABLE IF NOT EXISTS misconceptions(
  id TEXT PRIMARY KEY, spot_id TEXT NOT NULL, text TEXT NOT NULL, quote TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK(status IN ('suspected','active','repairing','resolved','dismissed')),
  source TEXT NOT NULL CHECK(source IN ('quiz','chat')),
  created_at REAL NOT NULL, touched_at REAL NOT NULL, repaired_at REAL, resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_misconceptions_spot ON misconceptions(spot_id, status);

-- D97：程序被强行结束也不丢的两样东西。mailbox 是用户发来还没处理完的话（见 personal/mailbox.py），
-- approvals 是等用户点头的写操作（见 personal/approval.py）。办完就把原文和参数清空，只留编号和结果
CREATE TABLE IF NOT EXISTS mailbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, text TEXT NOT NULL, if_busy TEXT NOT NULL,
  ref TEXT NOT NULL DEFAULT '', source_id TEXT, received_at REAL NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('waiting','doing','asked','done')), tries INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mailbox_source ON mailbox(channel, source_id) WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mailbox_state ON mailbox(state);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tool TEXT NOT NULL, args TEXT NOT NULL, summary TEXT NOT NULL,
  session TEXT NOT NULL, call_id TEXT NOT NULL, channel TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('asking','open','approved','doing','done','denied','expired')), answered_at REAL
);
CREATE INDEX IF NOT EXISTS idx_approvals_state ON approvals(state);
-- D97 第 2 步：steps 是这一轮里会改东西的每一步做没做完（见 personal/steps.py），一轮结束就删；
-- card_queue 是等着跟在回复后面发的卡片，发出去就删
CREATE TABLE IF NOT EXISTS steps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, at INTEGER NOT NULL, call_id TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL,
  touched INTEGER NOT NULL, done INTEGER NOT NULL, result TEXT NOT NULL, failed INTEGER NOT NULL, external INTEGER NOT NULL,
  data TEXT NOT NULL, agreed INTEGER NOT NULL DEFAULT 0, aside INTEGER NOT NULL DEFAULT 0, UNIQUE(session, at, call_id)
);
CREATE TABLE IF NOT EXISTS card_queue(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, card TEXT NOT NULL, fallback TEXT NOT NULL, at REAL NOT NULL
);

-- D100：重点清单（见 personal/focus.py）。focus_log 是每次改动，before 是动过的行原来的样子（新添的是 null），撤回用；
-- plan_changes 是“改了主意”牵连到的几处（见 personal/follow.py）：places 里每处的旧写法、新写法、改没改、怎么放回去
CREATE TABLE IF NOT EXISTS focus_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, level TEXT NOT NULL CHECK(level IN ('main','side','parked','done')),
  since TEXT NOT NULL, until TEXT, next TEXT NOT NULL DEFAULT '', quote TEXT NOT NULL DEFAULT '', session TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL, seen_at REAL NOT NULL, asked_at REAL
);
CREATE TABLE IF NOT EXISTS focus_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, by TEXT NOT NULL, quote TEXT NOT NULL DEFAULT '', item INTEGER NOT NULL,
  before TEXT NOT NULL, undone_at REAL
);
CREATE TABLE IF NOT EXISTS plan_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, quote TEXT NOT NULL, what TEXT NOT NULL, item INTEGER, origin TEXT NOT NULL,
  places TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('open','done','no','undone')), closed_at REAL
);
"""

# D67：测验作答的题型、提示次数和结果，对话证据这三列为 NULL。D93：作废的时间和原因，作废的行留着但不算数
MASTERY_COLUMNS = {"qtype": "TEXT", "hint_level": "INTEGER", "result": "TEXT", "voided_at": "REAL", "void_reason": "TEXT"}

# 老库升级（D40）：这些表加 space 列，老数据一律回填为学习空间。ALTER 只加列，不动原有数据
SPACE_COLUMNS = ("memories", "recalls", "reminders", "reading_queue")

# 任务统一视图（D41）：把原生任务、待读论文、提醒、疑问统一成 (source, id, space, goal, deadline, status, ts)，
# status 归一成 open / done / closed，只读，用来算任务完成率。每次启动重建，列有变化也不会留旧定义
TASK_VIEW = """
DROP VIEW IF EXISTS task_view;
CREATE VIEW task_view AS
  SELECT 'task' AS source, id, space, goal, deadline,
         CASE status WHEN 'done' THEN 'done' WHEN 'closed' THEN 'closed' ELSE 'open' END AS status,
         created_at AS ts
    FROM tasks
  UNION ALL
  SELECT 'reading', CAST(rq.item_id AS TEXT), rq.space, COALESCE(i.title, ''), NULL,
         CASE rq.status WHEN 'done' THEN 'done' WHEN 'dropped' THEN 'closed' ELSE 'open' END, rq.added_at
    FROM reading_queue rq LEFT JOIN items i ON i.id = rq.item_id
  UNION ALL
  SELECT 'reminder', id, space, text, due_at,
         CASE status WHEN 'open' THEN 'open' WHEN 'done' THEN 'done' ELSE 'closed' END, due_at
    FROM reminders
  UNION ALL
  SELECT 'question', q.id, 'study', q.text, NULL,
         CASE q.status WHEN 'resolved' THEN 'done' WHEN 'closed' THEN 'closed' ELSE 'open' END, q.created_at
    FROM questions q;
"""

KINDS = ("fact", "episode", "reflection")


class MemoryStore:
    def __init__(self, path, clock, *, blocked_keywords=()):
        self.clock = clock
        self._blocked_keywords: tuple[str, ...] = ()
        self._write_guard = make_write_guard(())
        self.set_blocked_keywords(blocked_keywords)
        self.db = sqlite3.connect(str(path), factory=Db)
        self.db.row_factory = sqlite3.Row
        self._migrate_items_source(path)
        self._migrate_tasks_kind(path)
        self._migrate_notes_kind(path)
        self.db.executescript(SCHEMA)
        self._merge_travel_space(path)
        for table in SPACE_COLUMNS:
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if "space" not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN space TEXT NOT NULL DEFAULT 'study'")
        # D74 ⑦：召回日志对上是哪个会话的哪一轮、是自动召回还是模型自己 memory_search 查的
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(recalls)")}
        for col, typ in (("session", "TEXT"), ("turn", "INTEGER"), ("via", "TEXT")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE recalls ADD COLUMN {col} {typ}")
        if "aside" not in {r["name"] for r in self.db.execute("PRAGMA table_info(steps)")}:       # D98 第 2 步：后台子 agent 的，不跟着对话的一轮删
            self.db.execute("ALTER TABLE steps ADD COLUMN aside INTEGER NOT NULL DEFAULT 0")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(mastery_events)")}
        for col, typ in MASTERY_COLUMNS.items():
            if col not in cols:
                self.db.execute(f"ALTER TABLE mastery_events ADD COLUMN {col} {typ}")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_memories_space ON memories(space, kind, valid_to)")
        self.db.executescript(TASK_VIEW)
        self.db.commit()
        try:  # 个别精简版 SQLite 没编译 FTS5：退化成纯向量检索
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(tokens)")
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False
        self.version = 0          # 每次写入加一，向量矩阵缓存据此失效
        self._matrix = None

    def _merge_travel_space(self, path) -> None:
        """D78：差旅空间并进生活。只改空间标签，记忆、任务、账目一条不少；行程和账目的关联靠 trip_id，不受影响。

        先把整个库备份成 .bak-before-d78，全部在一个事务里改，失败回滚。召回日志里的标签一起改：
        它记的是“当时允许哪些空间”，只改 memories 的话空间泄漏率会把老的差旅召回算成泄漏。"""
        tables = [r["name"] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        tables = [t for t in tables if t != "recalls" and
                  any(c["name"] == "space" for c in self.db.execute(f"PRAGMA table_info({t})"))]
        recall_cols = {c["name"] for c in self.db.execute("PRAGMA table_info(recalls)")}
        old = any(self.db.execute(f"SELECT 1 FROM {t} WHERE space = 'travel' LIMIT 1").fetchone() for t in tables)
        in_recalls = "space" in recall_cols and self.db.execute(
            "SELECT 1 FROM recalls WHERE space LIKE '%travel%' OR results LIKE '%\"space\": \"travel\"%' LIMIT 1").fetchone()
        if not old and not in_recalls:
            return
        self.db.commit()
        src = Path(str(path))
        if src.is_file():
            bak = src.with_name(src.name + ".bak-before-d78")
            if not bak.exists():
                backup = sqlite3.connect(str(bak))
                try:
                    self.db.backup(backup)
                finally:
                    backup.close()
        with self.db:
            for t in tables:
                self.db.execute(f"UPDATE {t} SET space = 'life' WHERE space = 'travel'")
            if in_recalls:
                self.db.execute("UPDATE recalls SET space = REPLACE(space, 'travel', 'life'),"
                                " results = REPLACE(results, '\"space\": \"travel\"', '\"space\": \"life\"')"
                                " WHERE space LIKE '%travel%' OR results LIKE '%\"space\": \"travel\"%'")

    def _migrate_items_source(self, path) -> None:
        """D63：items.source 的 CHECK 加上 'venue'。SQLite 改不了 CHECK，只能重建表。

        id 原样保留（feedback / reading_queue / briefs 都按 id 引用 items，没有外键）；
        重建前先把整个库文件复制成 .bak-before-d63，迁移在一个事务里做，失败就回滚。"""
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'").fetchone()
        if row is None or "'venue'" in (row["sql"] or ""):
            return
        src = Path(str(path))
        if src.is_file():
            bak = src.with_name(src.name + ".bak-before-d63")
            if not bak.exists():
                backup = sqlite3.connect(str(bak))
                try:
                    self.db.backup(backup)
                finally:
                    backup.close()
        # 显式 BEGIN：sqlite3 模块只在 DML 前隐式开事务，CREATE TABLE 会在事务外先提交，失败时留下残表。
        # task_view 引用了 items，改表名时 SQLite 会校验视图，先删掉（__init__ 随后用 TASK_VIEW 重建）。
        self.db.execute("BEGIN")
        try:
            self.db.execute("DROP VIEW IF EXISTS task_view")
            self.db.execute("DROP TABLE IF EXISTS items_d63")
            self.db.execute("""CREATE TABLE items_d63(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT CHECK(source IN ('arxiv','venue','x','podcast','blog','rss','mail','cal')),
  ext_id TEXT, url TEXT, title TEXT, published REAL,
  quarantined_json TEXT, fetched_at REAL,
  UNIQUE(source, ext_id))""")
            self.db.execute("INSERT INTO items_d63(id, source, ext_id, url, title, published, quarantined_json, fetched_at)"
                            " SELECT id, source, ext_id, url, title, published, quarantined_json, fetched_at FROM items")
            self.db.execute("DROP TABLE items")
            self.db.execute("ALTER TABLE items_d63 RENAME TO items")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _migrate_tasks_kind(self, path) -> None:
        """tasks 的 CHECK 只能靠重建表来改：D66 加 kind='path'，D73 加 kind='goal' 和 status='paused'。

        和 D63 一样先把整个库备份成 .bak-before-d73，迁移在一个显式事务里做，失败回滚。"""
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone()
        if row is None or ("'goal'" in (row["sql"] or "") and "'paused'" in (row["sql"] or "")):
            return
        src = Path(str(path))
        if src.is_file():
            bak = src.with_name(src.name + ".bak-before-d73")
            if not bak.exists():
                backup = sqlite3.connect(str(bak))
                try:
                    self.db.backup(backup)
                finally:
                    backup.close()
        cols = "id, kind, space, goal, deadline, constraints_json, steps_json, status, artifacts_json, created_at, updated_at, expires_at"
        self.db.execute("BEGIN")
        try:
            self.db.execute("DROP VIEW IF EXISTS task_view")     # 视图引用了 tasks，__init__ 随后重建
            self.db.execute("DROP TABLE IF EXISTS tasks_d73")
            self.db.execute("""CREATE TABLE tasks_d73(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('trip','path','goal')),
  space TEXT NOT NULL DEFAULT 'study', goal TEXT NOT NULL, deadline REAL,
  constraints_json TEXT NOT NULL DEFAULT '{}', steps_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL CHECK(status IN ('draft','active','paused','done','closed')),
  artifacts_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL)""")
            self.db.execute(f"INSERT INTO tasks_d73({cols}) SELECT {cols} FROM tasks")
            self.db.execute("DROP TABLE tasks")
            self.db.execute("ALTER TABLE tasks_d73 RENAME TO tasks")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _migrate_notes_kind(self, path) -> None:
        """D73：notes.kind 加上 'research'（Research/ 研究卡片）。notes 存着 agent_hash / owner，不能删了重扫，
        所以和 tasks 一样重建表搬数据；先备份成 .bak-before-d73-notes，显式事务，失败回滚。"""
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'notes'").fetchone()
        if row is None or "'research'" in (row["sql"] or ""):
            return
        src = Path(str(path))
        if src.is_file():
            bak = src.with_name(src.name + ".bak-before-d73-notes")
            if not bak.exists():
                backup = sqlite3.connect(str(bak))
                try:
                    self.db.backup(backup)
                finally:
                    backup.close()
        cols = "path, note_id, kind, title, hash, agent_hash, mtime, owner"
        self.db.execute("BEGIN")
        try:
            self.db.execute("DROP TABLE IF EXISTS notes_d73")
            self.db.execute("""CREATE TABLE notes_d73(
  path TEXT PRIMARY KEY, note_id TEXT UNIQUE,
  kind TEXT CHECK(kind IN ('spot','paper','playbook','moc','research','human')),
  title TEXT, hash TEXT, agent_hash TEXT, mtime REAL,
  owner TEXT CHECK(owner IN ('agent','human')))""")
            self.db.execute(f"INSERT INTO notes_d73({cols}) SELECT {cols} FROM notes")
            self.db.execute("DROP TABLE notes")
            self.db.execute("ALTER TABLE notes_d73 RENAME TO notes")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def set_blocked_keywords(self, keywords) -> None:
        self._blocked_keywords = tuple(str(k).strip() for k in (keywords or ()) if str(k).strip())
        self._write_guard = make_write_guard(self._blocked_keywords)

    def check_write(self, text: str) -> str:
        """校验待写入记忆/画像的文本是否命中黑名单；返回空串表示放行。"""
        return self._write_guard(text)

    def redact_sensitive(self, text: str) -> str:
        """日志类落盘（召回日志、trace 预览）用：命中敏感规则就整段换成脱敏占位，否则原样返回。"""
        reason = self.check_write(text or "")
        return redact_for_log(text, reason) if reason in SENSITIVE_REASONS else text

    def log_blocked(self, op: str, text: str, reason: str, *, actor: str, memory_id=None, label: str | None = None):
        """把被拦截的写入以脱敏形式记入 memory_events，既留痕又不泄露明文敏感信息。"""
        preview = redact_for_log(text, reason)
        if label:
            preview = f"[{label}] {preview}"
        with self.db:
            self.log(op, memory_id, None, preview, actor, f"blocked:{reason}")

    # ---------- 写 ----------
    def _insert(self, kind, text, importance, vec, source, evidence, valid_from, space=None) -> int:
        now = self.clock.time()
        cur = self.db.execute(
            "INSERT INTO memories(kind, text, importance, created_at, last_access, valid_from, source, evidence, embedding,"
            " space) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, text, float(importance), now, now, valid_from if valid_from is not None else now,
             json.dumps(source, ensure_ascii=False), json.dumps(list(evidence)),
             None if vec is None else np.asarray(vec, dtype=np.float32).tobytes(),
             space or DEFAULT_SPACE))
        mem_id = cur.lastrowid
        if self.fts:
            self.db.execute("INSERT INTO memories_fts(rowid, tokens) VALUES (?, ?)", (mem_id, tokenize(text)))
        self.version += 1
        return mem_id

    def log(self, op, memory_id, old_text, new_text, actor, reason=None):
        self.db.execute("INSERT INTO memory_events(ts, op, memory_id, old_text, new_text, actor, reason)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (self.clock.time(), op, memory_id, old_text, new_text, actor, reason))

    def add(self, kind, text, *, importance=5, vec=None, source=None, evidence=(), valid_from=None,
            actor="extractor", reason=None, space=None) -> int:
        """space：学习 / 生活 / 通用（D79 由抽取时标，不传算学习）。"""
        blocked = self.check_write(text)
        if blocked:
            self.log_blocked("BLOCKED", text, blocked, actor=actor)
            raise ValueError(f"记忆写入被安全策略拦截（{blocked}：{describe_reason(blocked)}）")
        with self.db:  # 一个事务：记忆行、全文索引、变更事件要么都写进去，要么都不写
            mem_id = self._insert(kind, text, importance, vec, source or {}, evidence, valid_from, space)
            self.log("ADD", mem_id, None, text, actor, reason)
        return mem_id

    def backup(self, tag: str) -> Path | None:
        """动一大批旧数据之前，把整个库存一份在旁边。同一件事只存第一次的：那才是改之前的样子。"""
        file = next((r["file"] for r in self.db.execute("PRAGMA database_list") if r["name"] == "main"), "")
        bak = Path(f"{file}.bak-before-{tag}")
        if not file or bak.exists():
            return bak if file else None
        self.db.commit()                              # 有没提交的写入时，备份会一直等下去
        copy = sqlite3.connect(str(bak))
        try:
            self.db.backup(copy)
        finally:
            copy.close()
        return bak

    def failed_archives(self, since: float) -> list[str]:
        """since 之后整理失败过、一条经历都没有的会话文件名。"""
        rows = self.db.execute("SELECT DISTINCT substr(new_text, 9, instr(new_text, '.jsonl') - 3) AS name FROM memory_events"
                               " WHERE op = 'ERROR' AND ts >= ? AND new_text LIKE 'archive:%.jsonl:%'", (since,))
        return [r["name"] for r in rows if not self.db.execute(
            "SELECT 1 FROM memories WHERE kind = 'episode' AND json_extract(source, '$.session') = ?", (r["name"],)).fetchone()]

    def supersede(self, old_id, new_text, *, importance, vec, source, actor="extractor", reason=None,
                  op="UPDATE", valid_from=None) -> int:
        """UPDATE：旧版本标记过期并指向新版本，新版本从现在起生效。用户手动改写时 op="EDIT"，指标里分开统计。
        照原话改正（FIX）、退回以前的一版（BACK）说的还是原来那件事，日期由 valid_from 照旧。"""
        blocked = self.check_write(new_text)
        if blocked:
            self.log_blocked("BLOCKED", new_text, blocked, actor=actor, memory_id=old_id)
            raise ValueError(f"记忆更新被安全策略拦截（{blocked}：{describe_reason(blocked)}）")
        old = self.get(old_id)
        now = self.clock.time()
        with self.db:
            new_id = self._insert(old["kind"], new_text, importance, vec, source, [], now if valid_from is None else valid_from, old.get("space"))   # 新版本留在原空间
            self.db.execute("UPDATE memories SET valid_to = ?, superseded_by = ? WHERE id = ?", (now, new_id, old_id))
            self.log(op, new_id, old["text"], new_text, actor, reason)
        return new_id

    def expire(self, mem_id, *, actor="extractor", reason=None, op="DELETE"):
        """DELETE：软删除。检索默认看不到它，include_expired=True 时还能查到。一次性的事过期用 op="EXPIRE"（expiry.py）。"""
        old = self.get(mem_id)
        with self.db:
            self.db.execute("UPDATE memories SET valid_to = ? WHERE id = ? AND valid_to IS NULL",
                            (self.clock.time(), mem_id))
            self.version += 1
            self.log(op, mem_id, old["text"], None, actor, reason)

    def set_until(self, mem_id, day: str):
        with self.db:
            self.db.execute("UPDATE memories SET source = json_set(source, '$.until', ?) WHERE id = ?", (day, mem_id))

    def past_until(self, day: str) -> list[tuple[int, str]]:
        """还生效、但约定的日期早于 day 的一次性事实。"""
        return [tuple(r) for r in self.db.execute(
            "SELECT id, json_extract(source, '$.until') AS until FROM memories"
            " WHERE kind = 'fact' AND valid_to IS NULL AND until < ?", (day,))]

    def disable(self, mem_id, *, actor="user", reason=None) -> bool:
        """用户停用（D44）：和抽取器的 DELETE 一样只写 valid_to，但事件记 DISABLE，能 enable 回来。"""
        old = self.get(mem_id)
        if old is None or old["valid_to"] is not None:
            return False
        with self.db:
            self.db.execute("UPDATE memories SET valid_to = ? WHERE id = ?", (self.clock.time(), mem_id))
            self.version += 1
            self.log("DISABLE", mem_id, old["text"], None, actor, reason)
        return True

    def enable(self, mem_id, *, actor="user", reason=None) -> bool:
        """恢复一条被停用 / 软删除的记忆。被新版本取代的（superseded_by）和已 forget 的不能恢复。"""
        old = self.get(mem_id)
        if old is None or old["valid_to"] is None or old["superseded_by"] or old["text"] == "[已遗忘]":
            return False
        with self.db:
            # 恢复 = 用户要留着：连“哪天过去”一起去掉，不然下一句话又把它当过期的停掉
            self.db.execute("UPDATE memories SET valid_to = NULL, source = json_remove(source, '$.until') WHERE id = ?", (mem_id,))
            self.version += 1
            self.log("ENABLE", mem_id, None, old["text"], actor, reason)
        return True

    def set_space(self, mem_id, space: str, *, actor="user") -> bool:
        """把一条记忆改到另一边（或通用，两边都带得到）；下一轮召回就生效。事件记 MOVE，原空间写在 old_text 里。"""
        old = self.get(mem_id)
        if old is None:
            return False
        with self.db:
            self.db.execute("UPDATE memories SET space = ? WHERE id = ?", (space, mem_id))
            self.version += 1
            self.log("MOVE", mem_id, old.get("space"), space, actor, "用户改了分类")
        return True

    def forget(self, mem_id, actor="user"):
        """用户要求“忘掉”：这才是真删。原文、向量、索引和事件里的原文一起抹掉，只留一条墓碑。"""
        with self.db:
            self.db.execute("UPDATE memories SET text = '[已遗忘]', embedding = NULL, valid_to = COALESCE(valid_to, ?)"
                            " WHERE id = ?", (self.clock.time(), mem_id))
            if self.fts:
                self.db.execute("DELETE FROM memories_fts WHERE rowid = ?", (mem_id,))
            self.db.execute("UPDATE memory_events SET old_text = NULL, new_text = NULL WHERE memory_id = ?", (mem_id,))
            # D74：召回日志里每条命中存着 200 字的文本快照，否认表存着原文和向量——都要一起抹掉，否则“真删”不真
            for r in self.db.execute("SELECT id, results FROM recalls WHERE results LIKE ?", (f'%"id": {int(mem_id)}%',)).fetchall():
                hits = json.loads(r["results"] or "[]")
                if any(h.get("id") == mem_id for h in hits):
                    hits = [{**h, "text": "[已遗忘]"} if h.get("id") == mem_id else h for h in hits]
                    self.db.execute("UPDATE recalls SET results = ? WHERE id = ?", (json.dumps(hits, ensure_ascii=False), r["id"]))
            self.db.execute("DELETE FROM memory_denials WHERE memory_id = ?", (mem_id,))
            self.db.execute("DELETE FROM kv WHERE key LIKE 'memory_fix:%' AND json_extract(value, '$.memory') = ?", (mem_id,))      # 没点的改正草稿里也有原文（D101）
            self.version += 1
            self.log("FORGET", mem_id, None, None, actor)

    def forgotten_spans(self, session: str) -> list[tuple[float, float]]:
        """彻底删除的记忆来自这段会话的哪几句：[(从哪个事件, 到哪个事件)]。日志是只追加的，原话还在，
        所以翻旧对话、整理经历时要跳过（D90）。经历只记了是哪段会话，删了它就整段都不翻。"""
        out = []
        for r in self.db.execute("SELECT source FROM memories WHERE text = '[已遗忘]' AND source LIKE ?", (f"%{session}%",)):
            src = json.loads(r["source"] or "{}")
            if src.get("session") == session:
                a, b = src.get("events") or (0, float("inf"))
                out.append((a, b))
        return out

    # ---------- 读 ----------
    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d.pop("embedding", None)
        d["source"] = json.loads(d["source"])
        d["evidence"] = json.loads(d["evidence"])
        return d

    def get(self, mem_id) -> dict | None:
        r = self.db.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        return self._row(r) if r else None

    def rows(self, ids) -> list[dict]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        by_id = {r["id"]: self._row(r) for r in self.db.execute(f"SELECT * FROM memories WHERE id IN ({marks})", list(ids))}
        return [by_id[i] for i in ids if i in by_id]

    @staticmethod
    def _space_clause(spaces, col="space") -> tuple[str, list]:
        if spaces is None:
            return "", []
        return f" AND {col} IN ({','.join('?' * len(spaces))})", list(spaces)

    def select(self, kinds=KINDS, *, include_expired=False, limit=None, order="id", spaces=None) -> list[dict]:
        marks = ",".join("?" * len(kinds))
        sp_sql, sp_args = self._space_clause(spaces)
        sql = f"SELECT * FROM memories WHERE kind IN ({marks})" + ("" if include_expired else " AND valid_to IS NULL") + sp_sql
        sql += f" ORDER BY {order} DESC" + (f" LIMIT {int(limit)}" if limit else "")
        return [self._row(r) for r in self.db.execute(sql, list(kinds) + sp_args)]

    def vectors(self, kinds=KINDS, include_expired=False, spaces=None):
        """返回 (ids, 归一化矩阵)。个人规模几万条以内，numpy 直接全量点积就是毫秒级，不用向量库。
        spaces=None 两边都看。"""
        key = (self.version, tuple(kinds), include_expired, tuple(spaces) if spaces is not None else None)
        if self._matrix and self._matrix[0] == key:
            return self._matrix[1], self._matrix[2]
        marks = ",".join("?" * len(kinds))
        sp_sql, sp_args = self._space_clause(spaces)
        sql = (f"SELECT id, embedding FROM memories WHERE kind IN ({marks}) AND embedding IS NOT NULL"
               + ("" if include_expired else " AND valid_to IS NULL") + sp_sql)
        rows = self.db.execute(sql, list(kinds) + sp_args).fetchall()
        ids = [r["id"] for r in rows]
        matrix = np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]) if rows else None
        self._matrix = (key, ids, matrix)
        return ids, matrix

    def keyword(self, query, kinds=KINDS, include_expired=False, limit=50, spaces=None) -> dict[int, float]:
        """FTS5 的 bm25() 越小越相关；这里换成 (0, 1] 的分数，第一名是 1。"""
        q = fts_query(query)
        if not self.fts or not q:
            return {}
        marks = ",".join("?" * len(kinds))
        sql = (f"SELECT m.id, bm25(memories_fts) AS s FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid"
               f" WHERE memories_fts MATCH ? AND m.kind IN ({marks})"
               + ("" if include_expired else " AND m.valid_to IS NULL") + self._space_clause(spaces, "m.space")[0]
               + " ORDER BY s LIMIT ?")
        try:
            rows = self.db.execute(sql, [q, *kinds, *(spaces or ()), limit]).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r["id"]: 1.0 / (1 + rank) for rank, r in enumerate(rows)}

    def events(self, limit=200) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM memory_events ORDER BY id DESC LIMIT ?", (limit,))]

    # ---------- 召回日志：/inspect 用来展示“这次请求注入了哪些记忆、各自几分” ----------
    def log_recall(self, query, hits, spaces=None, *, via="recall", lead=None):
        """space 列：自动召回记主边（lead:study / lead:life / lead:both，D79），按边筛选的记筛选条件，其余是 *。
        D79 以前的行记的是“当时允许哪些空间”，两种写法不会混。

        query 是用户这一轮的原话：命中密钥 / 证件号 / 公司边界词时脱敏后再落库（不变量 10）。
        12-12 防呆测试发现：用户说“记住我的 API key：sk-…”时模型拒绝了、记忆也没写，但召回日志把原话明文存进了 memory.db。"""
        from ...agent import CURRENT_RUN
        query = self.redact_sensitive(query)
        run = CURRENT_RUN.get() or {}
        with self.db.aside():
            self.db.execute("INSERT INTO recalls(ts, query, results, space, session, turn, via) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (self.clock.time(), query, json.dumps(hits, ensure_ascii=False),
                             f"lead:{lead}" if lead else ",".join(spaces) if spaces is not None else "*", run.get("session"), run.get("turn"), via))

    def recalls(self, limit=20) -> list[dict]:
        rows = self.db.execute("SELECT * FROM recalls ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "results": json.loads(r["results"])} for r in rows]

    # ---------- core blocks ----------
    def rule_quotes(self) -> list[str]:
        """现在生效的规则（D89）各自的原话：抽取事实时用来认出“这句已经记成规则了”。"""
        return [r[0] for r in self.db.execute("SELECT quote FROM user_rules WHERE valid_to IS NULL")]

    def blocks(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM core_blocks ORDER BY rowid")]

    def block(self, label) -> dict | None:
        r = self.db.execute("SELECT * FROM core_blocks WHERE label = ?", (label,)).fetchone()
        return dict(r) if r else None

    def ensure_block(self, label, value, limit_chars, description):
        with self.db:
            self.db.execute("INSERT INTO core_blocks(label, value, limit_chars, description, updated_at) VALUES (?, ?, ?, ?, ?)"
                            " ON CONFLICT(label) DO UPDATE SET description = excluded.description WHERE description != excluded.description",
                            (label, value, limit_chars, description, self.clock.time()))      # 说明是写给模型看的，改了老库也跟着换

    def set_block(self, label, value, *, actor, op="CORE_EDIT"):
        # 允许 value="" 用于清空/删光整个块；非空内容必须通过黑名单校验，防止密钥进常驻 system prompt
        if str(value or "").strip():
            blocked = self.check_write(value)
            if blocked:
                self.log_blocked("CORE_BLOCKED", value, blocked, actor=actor, label=label)
                raise ValueError(f"核心记忆写入被安全策略拦截（{blocked}：{describe_reason(blocked)}）")
        old = self.block(label)
        with self.db:
            self.db.execute("UPDATE core_blocks SET value = ?, updated_at = ? WHERE label = ?",
                            (value, self.clock.time(), label))
            self.log(op, None, f"[{label}] {old['value']}", f"[{label}] {value}", actor)

    # ---------- kv & embedding 缓存 ----------
    def kv_get(self, key, default=None):
        r = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def kv_set(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, json.dumps(value, ensure_ascii=False)))

    def cache_get(self, key):
        r = self.db.execute("SELECT vec FROM emb_cache WHERE key = ?", (key,)).fetchone()
        return np.frombuffer(r["vec"], dtype=np.float32) if r else None

    def cache_put(self, key, vec):
        with self.db.aside():
            self.db.execute("INSERT OR REPLACE INTO emb_cache(key, vec) VALUES (?, ?)",
                            (key, np.asarray(vec, dtype=np.float32).tobytes()))

    # ---------- 第二阶段 Daily：items / feedback / reading_queue / source_weights / briefs / reminders ----------
    @staticmethod
    def _item_row(r) -> dict:
        d = dict(r)
        raw = d.get("quarantined_json")
        d["quarantined_json"] = json.loads(raw) if isinstance(raw, str) and raw else raw
        return d

    def upsert_item(self, source: str, ext_id: str, url: str, title: str, published: float,
                    quarantined_json: dict | str | None = None, fetched_at: float | None = None) -> int:
        """按 (source, ext_id) 去重入库；已有则保留 id 并在需要时补写隔离输出。"""
        q_str = json.dumps(quarantined_json, ensure_ascii=False) if isinstance(quarantined_json, dict) else quarantined_json
        now = fetched_at if fetched_at is not None else self.clock.time()
        with self.db:
            row = self.db.execute("SELECT id FROM items WHERE source = ? AND ext_id = ?", (source, ext_id)).fetchone()
            if row:
                item_id = row["id"]
                if q_str is not None:
                    self.db.execute(
                        "UPDATE items SET quarantined_json = ?, url = COALESCE(NULLIF(?, ''), url),"
                        " title = COALESCE(NULLIF(?, ''), title), fetched_at = ? WHERE id = ?",
                        (q_str, url, title, now, item_id),
                    )
                return item_id
            cur = self.db.execute(
                "INSERT INTO items(source, ext_id, url, title, published, quarantined_json, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (source, ext_id, url, title, float(published), q_str, float(now)),
            )
            return cur.lastrowid

    def get_item(self, item_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return self._item_row(r) if r else None

    def _bump_weight(self, source_key: str, delta: float) -> float:
        row = self.db.execute("SELECT weight FROM source_weights WHERE source_key = ?", (source_key,)).fetchone()
        cur = float(row["weight"]) if row else 1.0
        nxt = round(min(3.0, max(0.2, cur + delta)), 4)
        self.db.execute(
            "INSERT INTO source_weights(source_key, weight) VALUES (?, ?)"
            " ON CONFLICT(source_key) DO UPDATE SET weight = excluded.weight",
            (source_key, nxt),
        )
        return nxt

    def record_feedback(self, item_id: int, action: str) -> dict:
        """记录早报按钮反馈，联动更新 reading_queue 与 source_weights。"""
        if action not in ("not_interested", "to_read", "deep_read", "useful", "useless"):
            raise ValueError(f"不支持的反馈动作: {action}")
        item = self.get_item(item_id)
        if item is None:
            raise ValueError(f"找不到条目 item_id={item_id}")
        now = self.clock.time()
        delta = 0.2 if action in ("to_read", "deep_read", "useful") else -0.2
        source_key = item["source"]
        netloc = urllib.parse.urlparse(item.get("url") or "").netloc.lower()
        with self.db:
            self.db.execute("INSERT INTO feedback(item_id, ts, action) VALUES (?, ?, ?)", (item_id, now, action))
            if action in ("to_read", "deep_read"):
                self.db.execute(
                    "INSERT INTO reading_queue(item_id, added_at, status) VALUES (?, ?, 'queued')"
                    " ON CONFLICT(item_id) DO UPDATE SET added_at = excluded.added_at,"
                    " status = CASE WHEN reading_queue.status = 'done' THEN 'done' ELSE 'queued' END",
                    (item_id, now),
                )
            elif action == "not_interested":
                self.db.execute("UPDATE reading_queue SET status = 'dropped' WHERE item_id = ?", (item_id,))
            weight = self._bump_weight(source_key, delta)
            if netloc:
                self._bump_weight(f"{source_key}:{netloc}", delta)
        return {"item_id": item_id, "action": action, "source_key": source_key, "weight": weight}

    def list_feedback(self, limit: int = 200) -> list[dict]:
        sql = ("SELECT f.*, i.source, i.title, i.url, i.quarantined_json FROM feedback f"
               " JOIN items i ON i.id = f.item_id ORDER BY f.ts DESC LIMIT ?")
        rows = []
        for r in self.db.execute(sql, (int(limit),)):
            d = self._item_row(r)
            rows.append(d)
        return rows

    def all_source_weights(self) -> dict[str, float]:
        return {r["source_key"]: float(r["weight"])
                for r in self.db.execute("SELECT source_key, weight FROM source_weights")}

    def list_reading_queue(self, status: str = "queued", limit: int = 50) -> list[dict]:
        sql = ("SELECT rq.*, i.source, i.ext_id, i.url, i.title, i.published, i.quarantined_json"
               " FROM reading_queue rq JOIN items i ON i.id = rq.item_id"
               " WHERE rq.status = ? ORDER BY rq.added_at DESC LIMIT ?")
        return [self._item_row(r) for r in self.db.execute(sql, (status, int(limit)))]

    def update_reading_status(self, item_id: int, status: str, *, note_path: str | None = None):
        with self.db:
            if note_path is not None:
                self.db.execute("UPDATE reading_queue SET status = ?, note_path = ? WHERE item_id = ?",
                                (status, note_path, item_id))
            else:
                self.db.execute("UPDATE reading_queue SET status = ? WHERE item_id = ?", (status, item_id))

    def save_brief(self, date: str, kind: str, items: list, text: str, sent_at: float | None = None):
        ts = sent_at if sent_at is not None else self.clock.time()
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO briefs(date, kind, items_json, text, sent_at) VALUES (?, ?, ?, ?, ?)",
                (date, kind, json.dumps(items, ensure_ascii=False), text, float(ts)),
            )

    def delete_brief(self, date: str, kind: str):
        """撤掉占位：固定消息写进 briefs 之后发送失败时，不能让它被当成「今天已发」。"""
        with self.db:
            self.db.execute("DELETE FROM briefs WHERE date = ? AND kind = ?", (date, kind))

    def get_brief(self, date: str, kind: str) -> dict | None:
        r = self.db.execute("SELECT * FROM briefs WHERE date = ? AND kind = ?", (date, kind)).fetchone()
        if not r:
            return None
        d = dict(r)
        parsed = json.loads(d["items_json"]) if d["items_json"] else []
        if isinstance(parsed, dict):
            d["items"] = parsed.get("items", [])
            d["plan"] = parsed.get("plan", [])
        else:
            d["items"] = parsed
            d["plan"] = []
        return d

    def add_reminder(self, id: str, text: str, due_at: float, origin: str, status: str = "open"):
        with self.db:
            self.db.execute(
                "INSERT INTO reminders(id, text, due_at, origin, status) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET text = excluded.text, due_at = excluded.due_at,"
                " origin = excluded.origin, status = excluded.status",
                (id, text, float(due_at), origin, status),
            )

    def list_reminders(self, status: str | None = "open") -> list[dict]:
        if status is None:
            return [dict(r) for r in self.db.execute("SELECT * FROM reminders ORDER BY due_at ASC")]
        return [dict(r) for r in self.db.execute("SELECT * FROM reminders WHERE status = ? ORDER BY due_at ASC", (status,))]

    def update_reminder_status(self, id: str, status: str):
        with self.db:
            self.db.execute("UPDATE reminders SET status = ? WHERE id = ?", (status, id))

    # ---------- 用户提醒的投递记录（D56） ----------
    def reminder_schedule(self, job_id: str, name: str, handler: str, text: str, due_at: float | None) -> int:
        """登记下一次触发：同一个任务只保留一条 scheduled（改期时更新它）。"""
        now = self.clock.time()
        with self.db:
            row = self.db.execute("SELECT id FROM reminder_log WHERE job_id = ? AND status = 'scheduled'",
                                  (job_id,)).fetchone()
            if row:
                self.db.execute("UPDATE reminder_log SET name = ?, handler = ?, text = ?, due_at = ? WHERE id = ?",
                                (name, handler, text, due_at, row["id"]))
                return int(row["id"])
            cur = self.db.execute(
                "INSERT INTO reminder_log(job_id, name, handler, text, due_at, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'scheduled', ?)", (job_id, name, handler, text, due_at, now))
            return int(cur.lastrowid)

    def reminder_begin(self, job_id: str, name: str, handler: str, text: str, due_at: float | None) -> int:
        """到点：把这次的 scheduled 记录转成 sending（没有就新建一条，比如老任务升级前就排好的）。"""
        row = self.db.execute("SELECT id FROM reminder_log WHERE job_id = ? AND status = 'scheduled'",
                              (job_id,)).fetchone()
        rid = int(row["id"]) if row else self.reminder_schedule(job_id, name, handler, text, due_at)
        with self.db:   # 保留原定的 due_at：“原定几点、实际几点发出”都要看得到
            self.db.execute("UPDATE reminder_log SET status = 'sending' WHERE id = ?", (rid,))
        return rid

    def reminder_finish(self, rid: int, status: str, *, attempts: int = 0, error: str | None = None,
                        text: str | None = None):
        now = self.clock.time()
        with self.db:
            self.db.execute(
                "UPDATE reminder_log SET status = ?, attempts = ?, error = ?, text = COALESCE(?, text),"
                " sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END WHERE id = ?",
                (status, attempts, (error or None) and error[:300], text, status, now, rid))

    def reminder_give_up_interrupted(self) -> int:
        with self.db:
            return self.db.execute("UPDATE reminder_log SET status = 'failed', error = '还没发出去网关就停了' WHERE status = 'sending'").rowcount

    def reminder_cancel(self, job_id: str) -> int:
        with self.db:
            return self.db.execute("UPDATE reminder_log SET status = 'cancelled' WHERE job_id = ? AND status = 'scheduled'",
                                   (job_id,)).rowcount

    def reminder_rows(self, *, status: str | None = None, limit: int = 20) -> list[dict]:
        sql, args = "SELECT * FROM reminder_log", []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY COALESCE(sent_at, due_at, created_at) DESC, id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.db.execute(sql, args)]

    def reminder_unreported_failures(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM reminder_log WHERE status = 'failed' AND reported = 0 ORDER BY due_at")]

    def reminder_mark_reported(self, ids):
        with self.db:
            self.db.executemany("UPDATE reminder_log SET reported = 1 WHERE id = ?", [(i,) for i in ids])

    # ---------- token 用量（D45） ----------
    def record_llm_usage(self, caller: str, usage: dict, *, trace_id: str | None = None):
        with self.db.aside():
            self.db.execute(
                "INSERT INTO llm_usage(ts, caller, model, kind, prompt_tokens, completion_tokens, estimated, trace_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.clock.time(), caller, usage.get("model", ""), usage.get("kind", ""),
                 int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0),
                 1 if usage.get("estimated") else 0, trace_id))

    def usage_rows(self, *, since: float | None = None, until: float | None = None,
                   trace_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM llm_usage WHERE 1=1", []
        if since is not None:
            sql += " AND ts >= ?"
            args.append(float(since))
        if until is not None:
            sql += " AND ts < ?"
            args.append(float(until))
        if trace_id:
            sql += " AND trace_id = ?"
            args.append(trace_id)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY id", args)]
