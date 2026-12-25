"""中文分词。SQLite FTS5 默认的 unicode61 分词器把一整串汉字当成一个词，中文关键词检索基本失效。
装了 jieba 就用 jieba 的搜索引擎模式；没装就把汉字切成相邻二元组（“上下文” → “上下 下文”），也能用。"""
import logging
import re

try:
    import jieba
    jieba.setLogLevel(logging.WARNING)
except ImportError:  # pragma: no cover - 取决于环境
    jieba = None

_CJK = re.compile(r"[一-鿿]+")
_WORD = re.compile(r"[a-z0-9_]+")
_STOP = {"的", "了", "是", "我", "你", "在", "和", "吗", "呢", "吧", "啊", "也", "就", "都", "要", "有", "这", "那", "个"}


def tokens(text: str) -> list[str]:
    text = text.lower()
    out = _WORD.findall(text)
    for run in _CJK.findall(text):
        if jieba:
            out += [w for w in jieba.cut_for_search(run) if w.strip() and w not in _STOP]
        elif len(run) == 1:
            out.append(run)
        else:
            out += [run[i:i + 2] for i in range(len(run) - 1)
                    if not (run[i] in _STOP and run[i + 1] in _STOP)]
    return out


def tokenize(text: str) -> str:
    return " ".join(tokens(text))


def fts_query(text: str) -> str:
    """把查询变成 FTS5 的 OR 查询；每个词加引号，避免撞上 FTS5 的语法关键字。"""
    uniq = list(dict.fromkeys(t for t in tokens(text) if t not in _STOP))
    return " OR ".join(f'"{t}"' for t in uniq[:32])

_NON_WORD = re.compile(r"[\W_]+")      # 核对原话时忽略空白和标点（含全角），模型常顺手改标点


def flat(text, limit: int | None = None) -> str:
    """压成一行、限长。模型给的标题、理由这类短文本入库前都过一遍。"""
    return " ".join(str(text or "").split())[:limit]


def squeeze(text) -> str:
    return _NON_WORD.sub("", str(text)).lower()


def evidence_ok(evidence: str, source: str, at_least: int = 12) -> bool:
    """依据是不是真的摘自原文。太短的不算：几个字什么都能匹配上。"""
    n = squeeze(evidence)
    return len(n) >= at_least and n in squeeze(source)


def check_verbatim(sections: dict[str, list[str]], user_texts: list[str]) -> list[str]:
    """返回没能在用户原话里找到的条目（不变量 3）。每条必须是某一条用户消息的片段（忽略空白、标点和大小写）。"""
    said = [squeeze(t) for t in user_texts]
    bad = []
    for items in sections.values():
        for quote in items:
            n = squeeze(quote)
            if len(n) < 2 or not any(n in t for t in said):
                bad.append(quote)
    return bad
