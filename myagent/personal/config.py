"""配置：路径、阈值和渠道参数。全部可以用环境变量覆盖，默认值对应设计决策表。"""
import os
from dataclasses import dataclass, field
from pathlib import Path

from .modules import MODULES
from .modules import parse as parse_modules


def split_paths(value: str | None) -> list[Path]:
    return [Path(p).expanduser() for p in (value or "").split(os.pathsep) if p.strip()]


def _keywords(value: str | None) -> list[str]:
    if not value:
        return []
    out: list[str] = []
    for part in value.replace("；", ";").replace("，", ",").replace(";", ",").split(","):
        kw = part.strip()
        if kw:
            out.append(kw)
    return out


@dataclass
class Config:
    home: Path                                   # 状态目录：会话、memory.db、cron.json、SOUL.md、HEARTBEAT.md
    notes_roots: list[Path] = field(default_factory=list)   # 只读的学习目录
    notes_write_dir: Path | None = None          # write_note 只能写这里
    vault: Path | None = None                    # Obsidian Vault 路径（agent 仅写 Spots/ Papers/ Playbooks/ MOC/）
    morning_brief_at: str = "07:30"
    evening_checkin_at: str = "21:30"
    morning_brief: str = "on"                    # D71 ⑨：on / off，对话里一句话就能关
    evening_checkin: str = "on"
    suggestions: str = "on"                      # D70 ⑧ 顺带建议的总开关
    idle_reset_hours: float = 4.0                # 空闲多久后开新会话
    daily_reset_hour: int = 4                    # 跨过这个整点也开新会话（OpenClaw 默认 atHour=4）
    quiet_hours: tuple[str, str] = ("23:00", "08:00")
    proactive_daily_cap: int = 3
    heartbeat_minutes: int = 30
    reflect_threshold: float = 150.0             # Generative Agents 的 importance 累计阈值
    recall_k: int = 8
    min_relevance: float = 0.3                   # 召回的最低余弦相似度，按你的 embedding 模型调
    facts_mode: str = "update"                   # update = Mem0 论文的四种操作；add_only = Mem0 v3
    approval_timeout: float = 300.0
    blocked_keywords: list[str] = field(default_factory=list)  # 禁止写入记忆/画像的敏感词（如公司名/内部代号）
    local_port: int = 0                          # 本机渠道端口（D55）；0 = 每次随机，实际端口写在 PA_HOME/gateway.json
    modules: set[str] = field(default_factory=lambda: set(MODULES))   # D70 ⑦：开启的功能模块。from_env 才有“默认只开官方的”；测试和评测直接构造，全开
    ext: dict[str, str] = field(default_factory=dict)       # 各扩展的设置项（清单的 [settings]），扩展用 orbit.setting(键) 取

    @classmethod
    def from_env(cls) -> "Config":
        from .settings import BY_KEY, DEFAULT_HOME, EXT_FIELDS

        def env(key, default=None):
            """字段表（settings.FIELDS）里有的键，默认值以字段表为准：设置页显示的默认值和实际生效的是同一个"""
            if default is None and key in BY_KEY:
                default = BY_KEY[key].default or None
            return os.environ.get(key) or default
        home = Path(env("PA_HOME", DEFAULT_HOME)).expanduser()
        vault = Path(env("PA_VAULT")).expanduser()        # 知识库（D70 ⑤）：没设置时是内置的默认目录，要写的时候才建
        # 学习目录没设置时只读知识库：用户在知识库里的手写笔记是掌握度证据（不变量 3），agent 要读得到
        notes_roots = split_paths(env("PA_NOTES_ROOTS")) or [vault]
        return cls(
            home=home,
            notes_roots=notes_roots,
            notes_write_dir=Path(env("PA_NOTES_WRITE_DIR")).expanduser() if env("PA_NOTES_WRITE_DIR") else None,
            vault=vault,
            morning_brief_at=env("PA_MORNING_BRIEF_AT"),
            evening_checkin_at=env("PA_EVENING_CHECKIN_AT"),
            morning_brief=env("PA_MORNING_BRIEF"),
            evening_checkin=env("PA_EVENING_CHECKIN"),
            suggestions=env("PA_SUGGESTIONS"),
            facts_mode=env("PA_FACTS_MODE"),
            blocked_keywords=_keywords(env("PA_BLOCKED_KEYWORDS")),
            local_port=int(env("PA_LOCAL_PORT") or 0),
            modules=parse_modules(env("PA_MODULES")),
            ext={f.key: env(f.key, "").strip() for f in EXT_FIELDS},
        )