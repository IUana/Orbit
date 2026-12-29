"""记忆与用户画像写入黑名单过滤器（#3 安全防线）。

目的：防止密钥/Token/密码、敏感证件号、原始堆栈噪声以及公司/实习边界词（不变量 10）
通过自动事实抽取、核心记忆工具或 /profile 命令进入长期记忆或常驻 system prompt。

设计对齐 review_filter.py：
- rejection_reason() 是唯一规则真源，所有写入点共用，避免多套规则漂移；
- 命中敏感规则时，审计日志必须经 redact_for_log() 脱敏，绝不把明文密钥落进 memory_events。
"""
import logging
import re
from collections.abc import Sequence

# 高置信度凭证/密钥格式（覆盖主流 API Key、GitHub/Slack/Google/AWS Token、JWT、PEM 私钥、Bearer）
_SECRET_PATTERNS = (
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[bpaors]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b", re.IGNORECASE),
)

_PRIVATE_KEY_BODY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(.+?)-----END", re.S)

# 敏感键赋值形态（如 MAIL_PASS=realpass123 / LLM_API_KEY: abcdef1234 / cookie=sid_123456）
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b[A-Z0-9_]*?(?:API_?KEY|APP_?SECRET|ACCESS_?TOKEN|REFRESH_?TOKEN|AUTH_?TOKEN"
    r"|SECRET_?KEY|PRIVATE_?KEY|MAIL_?PASS|PASSWORD|PASSWD|COOKIE|SESSION_?ID|CLIENT_?SECRET)"
    r"\s*[:=]\s*['\"]?([^\s'\";,]{6,})['\"]?"
)
_PLACEHOLDERS = frozenset({
    "your_key", "your_api_key", "your_token", "your_password", "your_secret",
    "placeholder", "example", "changeme", "redacted", "dummy", "sample", "none", "null",
})

# 18 位中国大陆身份证号（限定合法出生年份与月日，避免误伤普通长数字）
_CN_ID_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
# 显式语境下的银行卡号（16-19 位）
_BANK_CARD_RE = re.compile(r"(?:银行卡号?|信用卡号?|储蓄卡号?|卡号)\s*[:：是为]?\s*\d{4}(?:[\s-]?\d{4}){3,4}")

# 原始 Python 堆栈跟踪片段（一次性调试噪声，不应沉淀为长期记忆）
_TRACEBACK_PATTERNS = (
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(r'File "[^"]+", line \d+, in '),
)

SENSITIVE_REASONS = frozenset({"secret", "pii", "work_boundary"})
REASON_LABELS = {
    "empty": "内容为空",
    "secret": "疑似密钥/Token/密码或敏感配置赋值",
    "pii": "疑似身份证号/银行卡号等高敏个人证件信息",
    "traceback": "疑似原始堆栈跟踪等一次性调试噪声",
    "work_boundary": "命中公司/工作边界敏感词黑名单（PA_BLOCKED_KEYWORDS）",
}


def _is_placeholder(val: str) -> bool:
    v = val.strip().strip("<>[]{}").lower()
    if not v or v in _PLACEHOLDERS:
        return True
    # 全由重复掩码字符组成（如 ******** / xxxxxxxx）视为示例占位而非真实密钥
    return len(set(v)) == 1 and v[0] in "*x#.-_"


def _has_secret(text: str) -> bool:
    if any(p.search(text) for p in _SECRET_PATTERNS):
        return True
    for m in _SECRET_ASSIGN_RE.finditer(text):
        if not _is_placeholder(m.group(1)):
            return True
    return False


def swap_secrets(text: str, swap, *, assigned: bool = False) -> tuple[str, int]:
    """把文本里的密钥换成 swap(原文) 给的东西，返回 (新文本, 换了几处)。assigned：连“密码 = xxx”这种赋值也换，
    只适合配置文件，代码里 password = get_password() 太多了。"""
    count = 0

    def put(m, group=0):
        nonlocal count
        count += 1
        a, b = m.start(group) - m.start(), m.end(group) - m.start()
        return m.group(0)[:a] + swap(m.group(group)) + m.group(0)[b:]
    text = _PRIVATE_KEY_BODY.sub(lambda m: put(m, 1), text)
    for p in _SECRET_PATTERNS:
        if "PRIVATE KEY" not in p.pattern:
            text = p.sub(put, text)
    if assigned:
        text = _SECRET_ASSIGN_RE.sub(lambda m: m.group(0) if _is_placeholder(m.group(1)) else put(m, 1), text)
    return text, count


def _has_pii(text: str) -> bool:
    return bool(_CN_ID_RE.search(text) or _BANK_CARD_RE.search(text))


def _has_traceback(text: str) -> bool:
    return any(p.search(text) for p in _TRACEBACK_PATTERNS)


def _hits_work_boundary(text: str, blocked_keywords: Sequence[str]) -> bool:
    if not blocked_keywords:
        return False
    low = text.lower()
    for raw_kw in blocked_keywords:
        kw = str(raw_kw or "").strip()
        if len(kw) < 2:
            continue
        kw_low = kw.lower()
        # 短纯 ASCII 词用词边界，降低误伤（如内部缩写）；中文或较长词直接子串匹配
        if kw_low.isascii() and len(kw_low) <= 3:
            if re.search(rf"(?<![a-z0-9_]){re.escape(kw_low)}(?![a-z0-9_])", low):
                return True
        elif kw_low in low:
            return True
    return False


def rejection_reason(text: str, *, blocked_keywords: Sequence[str] = ()) -> str:
    """返回拒绝写入的原因码；允许写入时返回空字符串。"""
    s = str(text or "").strip()
    if not s:
        return "empty"
    if _has_secret(s):
        return "secret"
    if _has_pii(s):
        return "pii"
    if _hits_work_boundary(s, blocked_keywords):
        return "work_boundary"
    if _has_traceback(s):
        return "traceback"
    return ""


def describe_reason(reason: str) -> str:
    return REASON_LABELS.get(reason, reason or "未知原因")


def redact_for_log(text: str, reason: str) -> str:
    """被敏感规则拦截的内容绝不能以明文写进日志或 memory_events。"""
    s = str(text or "")
    if reason in SENSITIVE_REASONS:
        return f"[REDACTED:{reason} len={len(s)}]"
    return s[:80] + ("…" if len(s) > 80 else "")


def make_write_guard(blocked_keywords: Sequence[str] = ()):
    """生成绑定了自定义黑名单词表的校验函数，供 MemoryStore 与上层模块共用。"""
    kws = tuple(str(k).strip() for k in blocked_keywords if str(k).strip())

    def _guard(text: str) -> str:
        return rejection_reason(text, blocked_keywords=kws)

    return _guard


def log_blocked(text: str, *, reason: str, where: str, logger: logging.Logger) -> None:
    """记录脱敏后的拦截日志，禁止静默丢弃，也禁止泄露原文。"""
    logger.warning("拦截记忆写入：reason=%s where=%s preview=%s",
                   reason, where, redact_for_log(text, reason))
