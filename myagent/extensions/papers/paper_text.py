"""论文正文（D94 ①）：把 arXiv 网页版和 PDF 解析成一串带出处的段落，再按摘文找回它在哪一节、哪一页。只解析，不联网。

网页版（LaTeXML 生成）的章节、公式、图、表都是现成的结构，所以优先读它；PDF 只有一页页的文字，出处只能写到页码。
图只取图注，图片不进模型（D48）。参考文献丢掉；附录留着但标出来，默认不交给模型读。
"""
import re
import struct
import threading
import unicodedata
import zlib
from dataclasses import dataclass, field
from decimal import Decimal
from html.parser import HTMLParser

MIN_BODY = 6000          # 比这还短的不是一篇完整的论文：网页版转换失败，或者 PDF 是扫描版
MAX_PAGES = 80
BLOCK_CHARS = 2500       # 一张表、一个图框最多留这么长：有的表把几百条样例全列出来
BROKEN = 12_000          # 一个段落比这还长：arXiv 转换到一半坏了，后半篇全挤在一起（实测有一篇这样）
VOID = {"br", "img", "hr", "meta", "link", "input", "source", "wbr", "col", "area", "base", "embed", "track", "param"}
SECTIONS = {"ltx_section", "ltx_subsection", "ltx_subsubsection", "ltx_appendix", "ltx_part", "ltx_chapter"}
_PDFIUM = threading.Lock()              # pdfium 不能多线程同时用


class PaperError(Exception):
    """这篇读不了：文本直接给用户看。"""


@dataclass
class Block:
    where: str                          # §3.1 / 摘要 / 第 4 页
    text: str
    heading: str = ""
    kind: str = "text"                  # text / table / figure
    page: int = 0
    appendix: bool = False


@dataclass
class Figure:
    no: str
    caption: str
    images: list = field(default_factory=list)      # 网页版：相对地址，有的图只画在网页里、取不到；PDF 没有，按 page 截整页
    page: int = 0


@dataclass
class Paper:
    title: str = ""
    authors: str = ""
    version: str = ""                   # arXiv v2（2026-05-03）/ 正式版 PDF
    blocks: list = field(default_factory=list)
    figures: list = field(default_factory=list)

    def chars(self) -> int:
        return sum(len(b.text) for b in self.blocks if not b.appendix)

    def readable(self) -> list[Block]:
        """给模型读的那些段：不含参考文献和附录，附录里只留讲局限的（NeurIPS 常放在那里）。
        核对数字也只在这里找：参考文献里满是年份、页码和访问日期，对上了也是碰巧。"""
        return [b for b in self.blocks if not b.appendix or "limitation" in b.heading.lower()]


# ---------------- 数字和摘文 ----------------
_NUM = re.compile(r"\d+(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def numbers(text: str) -> set[str]:
    """文字里的数字，写法统一：1,000 和 1{,}000 是 1000，95.0 是 95。"""
    text = text.replace("{,}", ",").replace("\\,", "")
    return {format(Decimal(n.replace(",", "")).normalize(), "f") for n in _NUM.findall(text)}


_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_TEENS = dict(zip("ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(10, 20)))
_UNITS = dict(zip("one two three four five six seven eight nine".split(), range(1, 10)))
_WORDS = re.compile(rf"\b(?:({'|'.join(_TEENS)})|({'|'.join(_TENS)})(?:[- ]({'|'.join(_UNITS)}))?)\b", re.I)


def number_spans(text: str) -> list[tuple[set[str], int, int]]:
    """论文里的数字各在哪。英文写成单词的也认（eleven scenarios）：笔记里会写成 11。"""
    words = [({str(_TEENS.get((m[1] or "").lower(), 0) or _TENS[m[2].lower()] + _UNITS.get((m[3] or "").lower(), 0))}, *m.span())
             for m in _WORDS.finditer(text)]
    return [(numbers(m[0]), *m.span()) for m in _NUM.finditer(text)] + words


def written(text: str) -> set[str]:
    return numbers(text).union(*(n for n, _, _ in number_spans(text)))


def _letters(text: str) -> tuple[str, list[int]]:
    """只留字母数字、转小写，同时记住每个字符原来在哪：模型抄原文时常改标点和空格，PDF 会在词中间断行。"""
    out, at = [], []
    for i, c in enumerate(text):
        if c.isalnum():
            low = c.lower()
            out.append(low)
            at += [i] * len(low)
    return "".join(out), at


def find_quote(paper: Paper, quote: str, *, at_least: int = 16) -> tuple[Block, int, int] | None:
    """摘文在哪一段、从哪到哪。中间用省略号跳过几个词的，几截要按顺序出现在同一段里。找不到给 None。"""
    parts = [p for p in (_letters(x)[0] for x in re.split(r"\.{3,}|…+", str(quote or ""))) if len(p) >= 10]
    if sum(map(len, parts)) < at_least:
        return None
    for b in paper.blocks:
        flat, at = _letters(b.text)
        pos, first = 0, -1
        for p in parts:
            i = flat.find(p, pos)
            if i < 0:
                break
            first, pos = (i if first < 0 else first), i + len(p)
        else:
            return b, at[first], at[pos - 1] + 1
    return None


def passage(text: str, start: int, end: int, around: int = 320) -> dict:
    """摘文和它前后的一小段原文，页面展开时看。截断处退到词的边界。"""
    a, b = max(0, start - around), min(len(text), end + around)
    if a:
        a = text.find(" ", a, start) + 1 or a
    if b < len(text):
        b = text.rfind(" ", end, b) if text.rfind(" ", end, b) > 0 else b
    return {"before": ("…" if a else "") + text[a:start], "hit": text[start:end], "after": text[end:b] + ("…" if b < len(text) else "")}


def body(paper: Paper, limit: int) -> tuple[str, bool]:
    """给模型读的正文，带上章节标题。返回 (文字, 有没有因为太长截断)。"""
    out, here = [], None
    for b in paper.readable():
        if (b.where, b.heading) != here:
            here = (b.where, b.heading)
            out.append(f"\n## {b.where} {b.heading}".rstrip())
        out.append(b.text)
    text = "\n".join(out).strip()
    return text[:limit], len(text) > limit


# ---------------- arXiv 网页版 ----------------
class _Node:
    __slots__ = ("tag", "cls", "attrs", "kids")

    def __init__(self, tag, attrs):
        self.tag, self.attrs, self.kids = tag, dict(attrs), []
        self.cls = set((self.attrs.get("class") or "").split())


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = _Node("root", ())
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        n = _Node(tag, attrs)
        self.stack[-1].kids.append(n)
        if tag not in VOID:
            self.stack.append(n)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].kids.append(_Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].kids.append(data)


def _all(node, test):
    """深度优先找出全部符合条件的节点，找到的不再往里找。"""
    for k in node.kids:
        if isinstance(k, _Node):
            if test(k):
                yield k
            else:
                yield from _all(k, test)


def _math(node) -> str:
    tex = " ".join((node.attrs.get("alttext") or "").split())
    if re.fullmatch(r"[\d.,%\\\s+\-±]*", tex):
        return tex.replace("\\", "")                 # 只是个数字，不用写成公式
    return f"${tex}$" if tex else ""


def _raw(node, notes: list, cites: bool) -> str:
    if node.tag == "math":
        return _math(node)
    if node.tag in ("script", "style", "button", "annotation") or "ltx_tag_bibitem" in node.cls:
        return ""
    if node.tag == "br":
        return " "
    if "ltx_note" in node.cls and notes is not None:
        content = next(_all(node, lambda n: "ltx_note_content" in n.cls), node)
        notes.append(_raw(content, None, cites))
        return ""
    s = "".join(" ".join(re.split(r"\s+", k)) if isinstance(k, str) else _raw(k, notes, cites) for k in node.kids)       # 源码里的换行不是分段
    if node.tag == "cite" and not cites and re.fullmatch(r"\s*[(\[].*[)\]]\s*", s, re.S):
        return ""                                    # “(Zou et al., 2023)”“[12]”这类：模型摘原文时常漏掉，留着反而对不上
    if "ltx_tabular" in node.cls:
        return "\n" + s
    if node.tag == "li":
        return "\n- " + s.lstrip().removeprefix("•").lstrip()
    if "ltx_tr" in node.cls:
        return s.strip().strip("|") + "\n"
    if node.cls & {"ltx_td", "ltx_th"}:
        return " ".join(s.split()) + " | "
    if node.tag in ("p", "div", "table"):
        return s + "\n"
    return s


def _tidy(s: str) -> str:
    lines = (re.sub(r"\s+([,.;:)])", r"\1", " ".join(x.split())) for x in s.split("\n"))
    return "\n".join(x for x in lines if x.strip(" |"))


class _Html:
    def __init__(self, paper: Paper):
        self.p, self.after = paper, False            # after：过了参考文献，后面的都当附录，不管它叫什么

    def add(self, node, at, *, kind="text", prefix=""):
        notes = []
        text = _tidy(prefix + _raw(node, notes, False))
        if text:
            self.p.blocks.append(Block(at["where"], text[:BLOCK_CHARS] if kind != "text" else text, at["heading"], kind, appendix=at["appendix"]))
        for n in map(_tidy, notes):
            if n:
                self.p.blocks.append(Block(at["where"], f"脚注：{n}", at["heading"], appendix=at["appendix"]))

    def walk(self, node, at, run_in=""):
        """run_in：没有编号的小标题，接在它的第一段前面。"""
        for k in node.kids:
            if not isinstance(k, _Node):
                continue
            if k.cls & SECTIONS:
                self.section(k, at)
            elif "ltx_paragraph" in k.cls or "ltx_subparagraph" in k.cls:
                title = next(_all(k, lambda n: "ltx_title" in n.cls), None)
                self.walk(k, at, _tidy(_raw(title, None, False)).rstrip(".") + ". " if title else "")
            elif "ltx_abstract" in k.cls:
                self.walk(k, {**at, "where": "摘要", "heading": ""})
            elif k.tag == "figure":
                self.figure(k, at)
            elif "ltx_bibliography" in k.cls:
                self.after = True
            elif k.cls & {"ltx_title", "ltx_authors", "ltx_dates", "ltx_TOC", "ltx_page_footer"} or k.tag in ("nav", "footer", "script", "style"):
                continue
            elif "ltx_para" in k.cls or k.tag in ("p", "table", "ul", "ol", "dl"):
                self.add(k, at, prefix=run_in)
                run_in = ""
            else:
                self.walk(k, at, run_in)

    def section(self, node, at):
        title = next((k for k in node.kids if isinstance(k, _Node) and "ltx_title" in k.cls), None)
        tag = next(_all(title, lambda n: "ltx_tag" in n.cls), None) if title else None
        no = _tidy(_raw(tag, None, False)).removeprefix("Appendix").strip(" .") if tag else ""
        name = _tidy(_raw(title, None, False)).replace("\n", " ") if title else ""
        name = name.removeprefix(_tidy(_raw(tag, None, False))).strip(" .") if tag else name
        appendix = at["appendix"] or self.after or "ltx_appendix" in node.cls
        where = f"{'附录 ' if appendix else '§'}{no}" if no else (name or at["where"])
        self.walk(node, {"where": where, "heading": name if no else "", "appendix": appendix})

    def figure(self, node, at):
        kind = "table" if "ltx_table" in node.cls else "figure" if "ltx_figure" in node.cls else "text"
        if kind == "figure":
            captions = [n for n in _all(node, lambda n: n.tag == "figcaption")]
            caption = _tidy(_raw(captions[-1], None, False)).replace("\n", " ") if captions else ""
            if m := re.match(r"(?:Figure|Fig\.?)\s*(\d+)", caption):
                images = [src for n in _all(node, lambda n: n.tag in ("img", "object"))
                          if re.search(r"\.(png|jpe?g|gif|svg)$", src := n.attrs.get("src") or n.attrs.get("data") or "", re.I)]
                self.p.figures.append(Figure(m.group(1), caption[:600], images))
        self.add(node, at, kind=kind)


_NOT_NAME = re.compile(r"@|universit|institut|college|school|academy|laborator|research|department|contribut|author|\binc\b|\bltd\b", re.I)


def parse_html(page: str) -> Paper:
    """arXiv 的网页版。转换失败的（没几段正文）抛 PaperError，由调用方改读 PDF。"""
    tree = _Tree()
    tree.feed(page)
    article = next(_all(tree.root, lambda n: "ltx_document" in n.cls), None)
    if article is None:
        raise PaperError("不是 arXiv 的网页版论文")
    p = Paper()
    title = next(_all(article, lambda n: "ltx_title_document" in n.cls), None)
    p.title = _tidy(_raw(title, [], False)).replace("\n", " ") if title else ""
    people = " , ".join(_tidy(_raw(n, [], False)).split("\n")[0] for n in _all(article, lambda n: "ltx_personname" in n.cls))
    p.authors = "、".join(dict.fromkeys(x for part in re.split(r"[\d,*†‡§¶∗\\]+", people)
                                       if (x := part.strip(" .$^{}")) and not _NOT_NAME.search(x)))[:300]
    p.version = _version(page)
    _Html(p).walk(article, {"where": "正文", "heading": "", "appendix": False})
    if p.chars() < MIN_BODY or any(len(b.text) > BROKEN for b in p.blocks):
        raise PaperError("网页版的正文不完整")
    return p


MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _version(text: str) -> str:
    """arXiv 印在页边的那行字：arXiv:2605.01687v1 [cs.CL] 3 May 2026。网页版和 PDF 首页都有。"""
    m = re.search(r"arXiv:\S+?(v\d+)\s*\[[^\]]*\]\s*(\d{1,2}) ([A-Z][a-z]{2}) (\d{4})", text)
    return f"arXiv {m[1]}（{m[4]}-{MONTHS.index(m[3]) + 1:02d}-{int(m[2]):02d}）" if m and m[3] in MONTHS else ""


# ---------------- PDF ----------------
_REFS = re.compile(r"^\s*(?:\d+\.?\s+)?(?:references|bibliography)\s*$", re.I | re.M)
_CAPTION = re.compile(r"^\s*(?:Figure|FIGURE|Fig\.)\s*(\d+)\s*[:.|]\s*(.+(?:\n.+){0,3})", re.M)


def _open(data: bytes):
    try:
        import pypdfium2
    except ImportError as e:
        raise PaperError("读 PDF 要装 pypdfium2：pip install pypdfium2") from e
    try:
        return pypdfium2.PdfDocument(data)
    except Exception as e:
        raise PaperError("这份 PDF 打不开，可能损坏了或者有密码") from e


def parse_pdf(data: bytes) -> Paper:
    """一页一段，出处写到页码。参考文献之后的都当附录。"""
    with _PDFIUM:
        doc = _open(data)
        try:
            pages = [doc[i].get_textpage().get_text_range() for i in range(min(len(doc), MAX_PAGES))]
            title = (doc.get_metadata_dict().get("Title") or "").strip()
        finally:
            doc.close()
    # pdfium 用 U+FFFE / U+0002 表示行尾断词的连字符；连写字符 ﬁ 还原成 fi
    pages = [unicodedata.normalize("NFKC", re.sub("[\ufffe\x02]\\s*", "", t).replace("\r\n", "\n")) for t in pages]
    pages = [re.sub(rf"^\s*{no}\s*\n|\n\s*{no}\s*$", "\n", t) for no, t in enumerate(pages, 1)]          # 页码不是论文里的数字
    p, after = Paper(title=" ".join(title.split()), version=_version(pages[0]) if pages else ""), False
    for no, text in enumerate(pages, 1):
        cut = next((m for m in _REFS.finditer(text)), None) if not after and no > len(pages) * 0.3 else None
        for part, appendix in ((text[:cut.start()], False), (text[cut.start():], True)) if cut else ((text, after),):
            flat = " ".join(re.sub(r"(\w)-\n(\w)", r"\1\2", part).split())
            if flat:
                p.blocks.append(Block(f"第 {no} 页", flat, page=no, appendix=appendix))
        for m in _CAPTION.finditer(text[:cut.start()] if cut else "" if after else text):
            if all(f.no != m.group(1) for f in p.figures):
                p.figures.append(Figure(m.group(1), f"Figure {m.group(1)}: {' '.join(m.group(2).split())}"[:600], page=no))
        after = after or cut is not None
    if p.chars() < MIN_BODY:
        raise PaperError("这份 PDF 里几乎没有文字，多半是扫描版，读不了")
    return p


def page_png(data: bytes, page: int, width: int = 1200) -> bytes:
    """把一页画成 PNG。自己写 PNG 编码，不为这一处再装 Pillow。"""
    with _PDFIUM:
        doc = _open(data)
        try:
            sheet = doc[page - 1]
            rows = sheet.render(scale=width / sheet.get_width(), rev_byteorder=True).to_numpy().copy()
        finally:
            doc.close()
    h, w, n = rows.shape
    raw = b"".join(b"\0" + rows[y, :, :3].tobytes() for y in range(h)) if n >= 3 else b"".join(b"\0" + rows[y].tobytes() for y in range(h))
    chunk = lambda kind, d: struct.pack(">I", len(d)) + kind + d + struct.pack(">I", zlib.crc32(kind + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2 if n >= 3 else 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
