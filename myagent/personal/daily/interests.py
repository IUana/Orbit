"""一段文字和用户关心的话题对不对得上。论文和动态的排序共用，全由代码算，不调模型。"""
from ..memory.text import tokens
from ..profile import parse_proactive_prefs
from .arxiv import match_keywords


def token_set(text: str) -> set[str]:
    return {t for t in tokens(text) if len(t) >= 2}


def match_topic(topic: str, text: str, text_lower: str | None = None, toks: set[str] | None = None) -> bool:
    """后两个参数是 text 的小写和分词：同一段文字要对很多话题时先算好传进来。"""
    t = str(topic or "").strip().lower()
    if not t:
        return False
    if t.isascii() and " " not in t:       # 单个英文词按词边界找，免得 rsi 命中 diversity
        return bool(match_keywords(text, [t]))
    if t in (text.lower() if text_lower is None else text_lower):
        return True
    want = token_set(t)
    return bool(want) and want <= (token_set(text) if toks is None else toks)


def load_prefs(store) -> dict[str, list[str]]:
    """画像里写的关注主题、屏蔽主题等。"""
    block = store.block("proactive_prefs")
    return parse_proactive_prefs(block["value"] if block else "")
