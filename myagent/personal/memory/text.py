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