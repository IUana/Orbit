"""设置（D70 ⑥）：所有用户可调的配置集中在一张字段表里，给首启向导、设置页和自然语言改配置共用。
底座自己的写在这里；各扩展的写在它清单的 [settings] 里，合并进同一张表（D83）。

为什么要有这一层：以前配置散在 `.env` 的十几个环境变量和 PA_HOME 下的五个 TOML 里，默认值写在 config.py，
只有作者本人知道该填什么。现在：
- 标量配置（模型、路径、时间……）存 `PA_HOME/.env`，向导和设置页写这里；
- 进程环境变量和仓库 `.env`（开发用）优先级更高。被覆盖的字段在设置页标出来，免得用户改了却“没生效”；
- 五个 TOML 仍是各模块的真源，这里只做整份读写：写之前用 tomllib 校验、旧版本留 `.bak`；
- 密钥（`secret=True`）读出来只给末四位，写入时收到的还是那个掩码就当没改。

网关是唯一写这些文件的进程（D55），客户端经本机渠道的 `settings_*` 消息调用这里。
"""
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import modules
from .manifest import bundled
from .modules import DEFAULT as MODULES_DEFAULT
from .modules import MODULES as MODULE_NAMES

DEFAULT_HOME = "~/.myagent-personal"
MASK = "••••"


def default_kb_root() -> Path:
    """内置知识库的默认位置（D70 ⑤）。“文档”目录可能被 OneDrive 重定向或不存在：没有就放在用户目录下。"""
    docs = Path.home() / "Documents"
    return (docs if docs.is_dir() else Path.home()) / "MyAgent 知识库"


@dataclass(frozen=True)
class Field:
    key: str                 # 环境变量名，也是 PA_HOME/.env 里的键
    group: str               # 设置页里的哪一组；扩展的设置项写的是扩展名
    label: str
    default: str = ""
    kind: str = "str"        # str / secret / path / paths / time / int / choice / urls / keywords / url
    help: str = ""
    choices: tuple = ()
    restart: bool = True     # 改了要重启网关才生效（模型客户端、渠道都在启动时建好）
    required: bool = False   # 没有它网关不能对话（首启向导必须填）
    module: str = ""         # 扩展的设置项：PA_MODULES 里的这个名字开着才显示
    chat: tuple = ()         # 扩展的设置项：能在对话里改，用户可能怎么叫它


ON_OFF = ("on", "off")

GROUPS = {
    "modules": "功能模块", "model": "模型", "paths": "笔记与知识库", "schedule": "早报与晚间",
    "memory": "记忆与隐私", "ui": "界面", "developer": "开发者选项",
}

# 扩展的设置项都不用重启：用的时候才取（orbit.setting），改了网关还会把那个扩展重新加载一遍
EXT_FIELDS = tuple(Field(key, m.name, restart=False, **{"module": m.name, **{k: tuple(v) if isinstance(v, list) else v for k, v in d.items()}})
                   for m in bundled().values() for key, d in m.settings.items())

FIELDS: tuple[Field, ...] = (
    Field("PA_MODULES", "modules", "开启的功能模块", default=MODULES_DEFAULT, kind="modules", restart=False,
          choices=tuple(MODULE_NAMES), help="逗号分隔；没开的模块不出现在工具、命令、页面和早报里"),
    # 主模型：前台对话。BG_LLM_* / QUARANTINE_LLM_* 留空就沿用它（llm.py 的回退规则）
    Field("LLM_BASE_URL", "model", "对话模型 · 接口地址", kind="url", required=True),
    Field("LLM_MODEL_ID", "model", "对话模型 · 模型名", required=True),
    Field("LLM_API_KEY", "model", "对话模型 · API Key", kind="secret", required=True),
    Field("BG_LLM_BASE_URL", "model", "后台模型 · 接口地址", kind="url", help="记忆抽取、反思用；留空沿用对话模型"),
    Field("BG_LLM_MODEL_ID", "model", "后台模型 · 模型名", help="留空沿用对话模型"),
    Field("BG_LLM_API_KEY", "model", "后台模型 · API Key", kind="secret", help="留空沿用对话模型"),
    Field("QUARANTINE_LLM_BASE_URL", "model", "隔离分读模型 · 接口地址", kind="url",
          help="读邮件、论文原文的无工具模型；留空沿用后台模型"),
    Field("QUARANTINE_LLM_MODEL_ID", "model", "隔离分读模型 · 模型名", help="留空沿用后台模型"),
    Field("QUARANTINE_LLM_API_KEY", "model", "隔离分读模型 · API Key", kind="secret", help="留空沿用后台模型"),
    Field("EMB_BASE_URL", "model", "向量模型 · 接口地址", kind="url", required=True, help="记忆检索用的 embedding 接口"),
    Field("EMB_MODEL_ID", "model", "向量模型 · 模型名", required=True),
    Field("EMB_API_KEY", "model", "向量模型 · API Key", kind="secret", required=True),

    Field("PA_VAULT", "paths", "知识库目录", default=str(default_kb_root()), kind="path",
          help="知识点、论文笔记、Playbook 写在这里；格式兼容 Obsidian，已有 Vault 就指过去"),
    Field("PA_NOTES_ROOTS", "paths", "可读的学习目录", kind="paths", restart=True,
          help=f"agent 能读的目录，多个用 {os.pathsep} 分隔；留空 = 只读知识库"),
    Field("PA_NOTES_WRITE_DIR", "paths", "笔记写入目录", kind="path", help="agent 记的笔记只能写在这里；目录外的文件它只改副本"),

    Field("PA_MORNING_BRIEF", "schedule", "早报", default="on", kind="choice", choices=ON_OFF, restart=False,
          help="也可以直接跟我说“不用给我发早报了”"),
    Field("PA_MORNING_BRIEF_AT", "schedule", "早报时间", default="07:30", kind="time", restart=False),
    Field("PA_EVENING_CHECKIN", "schedule", "晚间消息", default="on", kind="choice", choices=ON_OFF, restart=False),
    Field("PA_EVENING_CHECKIN_AT", "schedule", "晚间消息时间", default="21:30", kind="time", restart=False),
    Field("PA_SUGGESTIONS", "schedule", "顺带建议", default="on", kind="choice", choices=ON_OFF, restart=False,
          help="回复后偶尔提一句可以接着做的事"),

    Field("PA_BLOCKED_KEYWORDS", "memory", "禁止写进记忆的词", kind="keywords", help="公司名、内部代号等，逗号分隔"),
    Field("PA_FACTS_MODE", "memory", "事实抽取方式", default="update", kind="choice", choices=("update", "add_only")),

    Field("PA_THEME", "ui", "终端配色", default="dark", kind="choice", choices=("dark", "light"), restart=False,
          help="终端界面下次启动时生效"),

    Field("PA_LOCAL_PORT", "developer", "本机渠道端口", default="0", kind="int", help="0 = 每次随机"),
    *EXT_FIELDS,
)
BY_KEY = {f.key: f for f in FIELDS}
# 底座里改了立即生效的字段 → Config 上的属性（网关的 apply_settings 负责同步，定时任务顺带重排）
LIVE = {"PA_MORNING_BRIEF_AT": "morning_brief_at", "PA_EVENING_CHECKIN_AT": "evening_checkin_at",
        "PA_MORNING_BRIEF": "morning_brief", "PA_EVENING_CHECKIN": "evening_checkin", "PA_SUGGESTIONS": "suggestions"}
# 能在对话里让 agent 改的字段（D70 ⑥）。密钥、路径、开发者选项不在里面：对话内容会进会话日志，
# 而路径和工作区一旦能被对话改，被注入的外部内容就可能诱导 agent 扩大自己的文件访问范围。
# D71 ⑨：改错了一键撤销的自动执行，功能模块仍要审批（config_actions.is_auto_key）
CHAT_SETTABLE = ("PA_MORNING_BRIEF", "PA_MORNING_BRIEF_AT", "PA_EVENING_CHECKIN", "PA_EVENING_CHECKIN_AT",
                 "PA_SUGGESTIONS", *(f.key for f in EXT_FIELDS if f.chat), "PA_MODULES", "PA_THEME")


class ConfigFile(NamedTuple):
    label: str
    owner: str = ""          # 哪个扩展的；空的是底座的
    reload: bool = False     # 改了要重新加载这个扩展（它在 register 里就读了）


# 整份读写的配置文件。都不用重启：autonomy.toml 写完由网关重新读，扩展的要么每次用都重新读、要么重新加载扩展
CONFIG_FILES = {
    "autonomy.toml": ConfigFile("工具自主权：只能把单个工具调严"),
    **{f: ConfigFile(label, m.name, reload) for m in bundled().values() for f, (label, reload) in m.files.items()},
}

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SAFE = re.compile(r"^[A-Za-z0-9_./:@,+=-]*$")
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class SettingsError(ValueError):
    """校验失败：文本直接给用户看。"""


def home_dir() -> Path:
    return Path(os.environ.get("PA_HOME", DEFAULT_HOME)).expanduser()


_external: set[str] | None = None   # load_env 之前就在进程环境里的键（含仓库 .env）：设置页标“被覆盖”
_from_home: set[str] = set()        # 从 PA_HOME/.env 读进进程环境的键：传给子进程前要去掉（见 child_env）


def load_env(home: Path | None = None, *, dev_env: bool = True) -> Path:
    """先读仓库 / 当前目录的 .env（开发用），再读 PA_HOME/.env（向导和设置页写的）。都不覆盖已有的环境变量，
    所以优先级是：进程环境变量 > 仓库 .env > PA_HOME/.env > 字段默认值。返回 PA_HOME。
    dev_env=False 跳过仓库 .env（测试用：测试不能读真实密钥）。环境变量 PA_DEV_ENV=0 效果相同：
    桌面壳冒烟测试、演示新用户首启时用临时 PA_HOME，不能让仓库 .env 里的真实密钥混进来。"""
    global _external, _from_home
    try:
        from dotenv import load_dotenv
    except ImportError:
        load_dotenv = None
    if load_dotenv is not None and dev_env and os.environ.get("PA_DEV_ENV", "1") != "0":
        load_dotenv()
    home = Path(home) if home else home_dir()
    # 可能被调第二次（无控制台的网关先为重定向输出调一次）：上一次从 PA_HOME/.env 读进来的键不算外部
    _external = {f.key for f in FIELDS if f.key in os.environ} - _from_home
    if load_dotenv is not None and (home / ".env").is_file():
        before = set(os.environ)
        load_dotenv(home / ".env", override=False)
        _from_home |= set(os.environ) - before
    return home


def child_env() -> dict[str, str]:
    """给子进程（orbit start 拉起的网关）的环境：去掉从 PA_HOME/.env 读进来的键，子进程自己会再读一遍。
    不去掉的话，子进程会把这些键当成外部环境变量：设置页误标“被环境变量覆盖”，在设置页改了也不生效。"""
    return {k: v for k, v in os.environ.items() if k not in _from_home}


def env_path(home: Path) -> Path:
    return Path(home) / ".env"


def read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        from dotenv import dotenv_values
        return {k: v for k, v in dotenv_values(path).items() if v is not None}
    except ImportError:          # 没装 python-dotenv：只认最简单的 KEY=VALUE
        out = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            m = _LINE.match(line)
            if m:
                out[m.group(1)] = line.split("=", 1)[1].strip().strip("'\"")
        return out


def mask(value: str) -> str:
    return f"{MASK}{value[-4:]}" if len(value) > 8 else (MASK if value else "")


def _quote(value: str) -> str:
    """写回 .env 时的引号：Windows 路径的反斜杠在双引号里会被当转义，所以优先单引号（字面量）。"""
    if _SAFE.match(value):
        return value
    if "'" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def validate(f: Field, value: str) -> str:
    """返回规范化后的值；不合法抛 SettingsError。空字符串 = 恢复默认（从文件里删掉这一项）。"""
    value = str(value).strip()
    if "\n" in value or "\r" in value:
        raise SettingsError(f"{f.label}：不能有换行")
    if not value:
        return ""
    if f.kind == "time" and not _TIME.match(value):
        raise SettingsError(f"{f.label}：时间要写成 HH:MM，比如 07:30")
    if f.kind == "int":
        try:
            n = int(value)
        except ValueError:
            raise SettingsError(f"{f.label}：要填整数") from None
        if f.key == "PA_LOCAL_PORT" and not 0 <= n <= 65535:
            raise SettingsError(f"{f.label}：端口在 0–65535 之间")
        value = str(n)
    if f.kind == "modules":
        try:
            value = modules.complete(value)
        except ValueError as e:
            raise SettingsError(f"{f.label}：{e}") from None
    if f.kind == "choice" and value not in f.choices:
        raise SettingsError(f"{f.label}：只能是 {' / '.join(f.choices)}")
    if f.kind == "url" and not re.match(r"^https?://\S+$", value):
        raise SettingsError(f"{f.label}：要以 http:// 或 https:// 开头")
    if f.kind in ("path", "paths"):
        parts = [p for p in value.split(os.pathsep) if p.strip()] if f.kind == "paths" else [value]
        for p in parts:
            if not Path(p).expanduser().is_absolute():
                raise SettingsError(f"{f.label}：{p} 要写绝对路径")
    return value


class Settings:
    def __init__(self, home: Path, *, external: set[str] | None = None, environ=None):
        self.home = Path(home)
        self.environ = os.environ if environ is None else environ
        # 测试可以直接传；默认用 load_env 记下的那份。没调用过 load_env 时，凡是环境里有的都算外部
        self.external = external if external is not None else (
            _external if _external is not None else {f.key for f in FIELDS if f.key in self.environ})

    # ---------- 标量 ----------
    def _source(self, f: Field, file_vals: dict) -> tuple[str, str]:
        if f.key in self.external and self.environ.get(f.key):
            return "env", self.environ[f.key]
        if file_vals.get(f.key):
            return "file", file_vals[f.key]
        return "default", f.default

    def enabled(self, file_vals: dict | None = None) -> set[str]:
        """按现在的设置，哪些功能模块开着。"""
        return modules.parse(self._source(BY_KEY["PA_MODULES"], read_env_file(env_path(self.home)) if file_vals is None else file_vals)[1])

    def view(self) -> dict:
        """给设置页 / 向导：底座的字段按分组列，扩展的跟着扩展列；每个字段带当前值、来源和说明，密钥只给末四位。"""
        file_vals = read_env_file(env_path(self.home))
        on = self.enabled(file_vals)
        groups = {g: {"label": label, "fields": []} for g, label in GROUPS.items()}
        extensions = {x["name"]: {**x, "on": x["name"] in on, "fields": []} for x in modules.LISTING}
        for f in FIELDS:
            source, value = self._source(f, file_vals)
            value = modules.shown(value) if f.kind == "modules" else value
            item = {"key": f.key, "label": f.label, "kind": f.kind, "help": f.help, "default": f.default,
                    "source": source, "set": bool(value), "required": f.required, "restart": f.restart,
                    "value": mask(value) if f.kind == "secret" else value}
            if f.choices:
                item["choices"] = list(f.choices)
            (extensions[f.module] if f.module else groups[f.group])["fields"].append(item)
        return {"env_file": str(env_path(self.home)), "groups": groups, "extensions": list(extensions.values()),
                "missing": self.missing(file_vals)}

    def missing(self, file_vals: dict | None = None) -> list[str]:
        """必填但还没填的字段（首启向导据此判断要不要弹出来）。"""
        file_vals = read_env_file(env_path(self.home)) if file_vals is None else file_vals
        return [f.key for f in FIELDS if f.required and not self._source(f, file_vals)[1]]

    def update(self, changes: dict) -> dict:
        """写 PA_HOME/.env：先全部校验，有一项不合法就一项都不写。返回 {changed, restart, overridden}。"""
        unknown = [k for k in changes if k not in BY_KEY]
        if unknown:
            raise SettingsError("不认识的设置项：" + "、".join(unknown))
        path = env_path(self.home)
        current = read_env_file(path)
        new: dict[str, str] = {}
        for key, raw in changes.items():
            f = BY_KEY[key]
            if raw is None:
                continue
            raw = str(raw)
            if f.kind == "secret" and raw.startswith(MASK):     # 设置页回传的掩码：没改
                continue
            new[key] = validate(f, raw)
        changed = [k for k, v in new.items() if current.get(k, "") != v]
        if changed:
            self._write_env(path, {k: new[k] for k in changed})
            for k in changed:            # 让本进程后面读到的也是新值（被外部覆盖的保持外部值）
                if k not in self.external:
                    if new[k]:
                        self.environ[k] = new[k]
                    else:
                        self.environ.pop(k, None)
        return {"changed": changed, "restart": any(BY_KEY[k].restart for k in changed),
                "overridden": [k for k in changed if k in self.external]}

    def _write_env(self, path: Path, updates: dict[str, str]):
        """原地改：保留注释、空行和不认识的键；值为空就删掉那一行（恢复默认）。旧文件留一份 .env.bak。"""
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        seen, out = set(), []
        for line in lines:
            m = _LINE.match(line)
            if m and m.group(1) in updates:
                key = m.group(1)
                if key in seen or not updates[key]:
                    continue                      # 重复的旧行、要删除的行都去掉
                seen.add(key)
                out.append(f"{key}={_quote(updates[key])}")
            else:
                out.append(line)
        for key, value in updates.items():
            if key not in seen and value:
                out.append(f"{key}={_quote(value)}")
        atomic_write(path, "\n".join(out) + "\n")

    # ---------- TOML 配置文件 ----------
    def files(self) -> list[dict]:
        """没开的扩展的配置文件不列。"""
        off = set(modules.MODULES) - self.enabled()
        return [{"name": n, "label": f.label, "exists": (self.home / n).is_file()} for n, f in CONFIG_FILES.items() if f.owner not in off]

    def read_file(self, name: str) -> dict:
        path = self._file(name)
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        return {"name": name, "exists": path.is_file(), "text": text, "label": CONFIG_FILES[name].label}

    def write_file(self, name: str, text: str) -> dict:
        """整份替换。TOML 写错就拒绝（模块读到坏文件会回退默认值，用户会以为改了却没生效）。"""
        path = self._file(name)
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            raise SettingsError(f"{name} 不是合法的 TOML：{e}") from None
        atomic_write(path, text if text.endswith("\n") or not text else text + "\n")
        return {"name": name}

    def _file(self, name: str) -> Path:
        if name not in CONFIG_FILES:            # 只认白名单里的文件名，防止借这个接口写别的路径
            raise SettingsError(f"不认识的配置文件：{name}")
        return self.home / name


def atomic_write(path: Path, text: str):
    """先写临时文件再替换；原文件留一份 .bak，写坏了能找回。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        bak = path.with_name(path.name + ".bak")
        bak.write_bytes(path.read_bytes())
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


# ---------- 未配置模型时的启动（D70 P1a） ----------
class NotConfigured(RuntimeError):
    """缺模型配置时任何模型 / embedding 调用都抛这个；网关把它翻成“先完成向导”。"""


def setup_hint(missing: list[str]) -> str:
    labels = "、".join(BY_KEY[k].label for k in missing if k in BY_KEY) or "模型配置"
    return f"还没配置好模型（缺：{labels}）。打开设置完成首启向导，保存后重启网关就能对话了。"


class Unconfigured:
    """占位的模型 / embedding 客户端：让网关在没有 key 的情况下也能起来，向导和设置页才连得上它。
    以前缺 LLM_* 或 EMB_* 时网关启动就抛 KeyError，用户连改配置的入口都没有。"""
    model = "unconfigured"
    context_window = 128_000

    def __init__(self, missing: list[str]):
        self.missing = list(missing)
        self.on_usage = None

    def _fail(self):
        raise NotConfigured(setup_hint(self.missing))

    async def stream(self, messages, tools, on_delta=None):
        self._fail()

    async def complete(self, messages, *, json_mode=False, effort=None):
        self._fail()

    async def embed(self, texts):
        self._fail()
