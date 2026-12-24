"""复习概念推荐与写时校验过滤器。

背景：后台概念抽取会把环境变量（含括注变体如「笔记工具可读范围(PA_NOTES_ROOTS)」）、
路径、工具运维搭配（如「conda环境」「cron提醒」）、配置项以及本助理自身的交互元功能
（如「文件读取逐次审批」）误当成“学习知识点”。

这里集中定义唯一规则真源 rejection_reason()，所有写入点、推荐入口、证据抽取、召回和
图谱导出共用同一套规则，避免多处规则漂移。
"""
import logging
import re

# 常见命令行/开发环境/运维工具名
_TOOLS = frozenset({
    "conda", "miniconda", "anaconda", "pip", "pip3", "pipx", "uv",
    "python", "python3", "git", "github", "node", "npm", "yarn", "pnpm", "npx",
    "docker", "kubectl", "jupyter", "vscode", "powershell", "cmd", "bash",
    "zsh", "wsl", "winget", "choco", "cuda", "cudnn", "nvidia", "venv",
    "virtualenv", "pyenv", "nvm", "ssh", "curl", "wget", "make", "cmake",
    "cron", "crontab", "systemd", "tmux", "pytest", "sqlite", "sqlite3",
    "obsidian", "feishu", "lark", "dotenv",
})
_TOOL_RE = re.compile(r"^(?P<name>[a-z][a-z0-9]*?)(?:\.exe)?(?:\s*v?\d+(?:\.\d+)*)?$")
# 工具名 + 运维/使用后缀搭配（如 conda环境、cron提醒、pip 安装、git 配置），
# 不误伤真正的学科原理概念（如 "Python 内存模型"、"Docker 隔离原理"）。
_TOOL_OPS_RE = re.compile(
    r"(?i)(?:^|[\s(（【\[/])(?:"
    + "|".join(sorted(_TOOLS, key=len, reverse=True))
    + r")(?:\.exe)?\s*(?:环境|虚拟环境|配置|安装|激活|命令|脚本|提醒|定时任务|任务|路径|目录|报错|日志|插件|客户端|长连接|同步|备份|版本|升级|切换)"
)

_DRIVE_RE = re.compile(r"(?:^|[\s(（`\"'：:])[a-z]:[\\/]", re.IGNORECASE)
_PA_ENV_RE = re.compile(r"(?<![A-Za-z0-9_])PA_[A-Z0-9_]+")
# 全大写 + 下划线配置标识符：整串匹配、括号内嵌或常见配置前缀任意位置出现
_CONFIG_FULL_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
_CONFIG_PAREN_RE = re.compile(r"[(（]\s*[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\s*[)）]")
_CONFIG_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:LLM|BG_LLM|QUARANTINE_LLM|REVIEW_LLM|EMB|FEISHU|MAIL|CAL)_[A-Z0-9_]+"
)

# 常见工程文件后缀与正斜杠多段路径（排除简短 A/B 或 I/O 类概念名）
_FILE_EXT_RE = re.compile(
    r"(?i)(?:^|[\s(（`\"'：:/\\])(?:\.env|[A-Za-z0-9_.-]+\.(?:md|db|env|toml|json|yaml|yml|py|ps1|sh|log|sqlite|jsonl|txt|ini|cfg))(?=$|[\s)）`\"'，。；：])"
)
_POSIX_PATH_RE = re.compile(r"(?:^|[\s(（`\"'：:])(?:~/|/[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+|[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)")

# 本助理（MyAgent）自身交互规则、权限配置与运维短语，绝不是值得间隔重复复习的学科概念
_APP_META_PHRASES = (
    "逐次审批", "审批流", "审批机制", "工具可读范围", "可读范围", "目录白名单",
    "路径配置", "环境变量", "配置文件", "笔记工具", "飞书长连接", "飞书卡片",
    "飞书回调", "早报排版", "早报推送", "晚间打卡", "定时提醒", "开机补发",
    "开机自启动", "本地自启动", "密钥配置", "提醒配置", "工作区白名单",
)


def _is_env_var(name: str) -> bool:
    s = name.strip()
    return s.upper().startswith("PA_") or bool(_PA_ENV_RE.search(s))


def _is_path(name: str) -> bool:
    s = name.strip().strip("`\"'")
    if "\\" in s or _DRIVE_RE.search(s):
        return True
    if "~/" in s or _POSIX_PATH_RE.search(s):
        return True
    if _FILE_EXT_RE.search(s):
        return True
    return False


def _is_tool(name: str) -> bool:
    s = name.strip().strip("`\"'")
    if not s:
        return False
    m = _TOOL_RE.match(s.lower())
    if m and m.group("name") in _TOOLS:
        return True
    return bool(_TOOL_OPS_RE.search(s))


def _is_config_identifier(name: str) -> bool:
    s = name.strip()
    return bool(
        _CONFIG_FULL_RE.match(s)
        or _CONFIG_PAREN_RE.search(s)
        or _CONFIG_PREFIX_RE.search(s)
    )


def _is_app_meta(name: str) -> bool:
    s = name.strip()
    return any(p in s for p in _APP_META_PHRASES)


def rejection_reason(name: str) -> str:
    """返回不可复习的原因分类；可复习时返回空串。

    判定顺序与 is_reviewable_concept 完全一致，写时校验用它记日志，避免多套规则漂移。
    """
    s = str(name or "").strip()
    if not s:
        return "empty"
    if _is_env_var(s):
        return "env_var"
    if _is_path(s):
        return "path"
    if _is_tool(s):
        return "tool"
    if _is_config_identifier(s):
        return "config_identifier"
    if _is_app_meta(s):
        return "app_meta"
    return ""


def is_reviewable_concept(name: str) -> bool:
    """判断一个概念名是否值得作为复习推荐。空名一律不推荐。"""
    return not rejection_reason(name)


def log_rejected(name: str, *, where: str, logger: logging.Logger) -> None:
    """写时校验的拒绝日志：被拒条目必须留痕，禁止静默丢弃。"""
    logger.info("拒绝写入概念：name=%r reason=%s where=%s",
                str(name or "")[:120], rejection_reason(name), where)


def filter_reviewable(items, *, key: str = "title"):
    """按原顺序剔除脏概念；items 可以是 dict（按 key 取名字）或纯字符串。"""
    out = []
    for it in items:
        name = it if isinstance(it, str) else it.get(key, "")
        if is_reviewable_concept(name):
            out.append(it)
    return out
