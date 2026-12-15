"""Daily 数据源公共定义与 sources.toml 配置读取（仅用标准库 tomllib）。"""
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_SECURITY_KEYWORDS = [
    # PII Extraction
    "pii extraction",
    "personally identifiable",
    "training data extraction",
    "privacy leakage",
    "pii",
    # Model Memorization
    "model memorization",
    "memorization",
    "verbatim memorization",
    "membership inference",
    # Eval
    "llm evaluation",
    "agent evaluation",
    "model evaluation",
    "llm-as-a-judge",
    "evaluation benchmark",
    "eval",
    # RSI (Recursive Self-Improvement)
    "recursive self-improvement",
    "self-improving",
    "self-improvement",
    "self-evolving",
    "rsi",
]


@dataclass
class RawItem:
    source: str
    ext_id: str
    url: str
    title: str
    published: float
    body: str
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def load_sources_config(home: Path, modules: set[str] | None = None) -> dict:
    """读取 PA_HOME/sources.toml；不存在时返回 AI Security 默认配置。
    modules（D70 ⑦）里没有 papers 时，顶会论文池和 arXiv 都关掉，不管 sources.toml 怎么写。"""
    cfg = _load_sources_config(home)
    if modules is not None and "papers" not in modules:
        cfg["venues_enabled"] = cfg["arxiv_enabled"] = False
    return cfg


def _load_sources_config(home: Path) -> dict:
    cfg = {
        "keywords": list(DEFAULT_SECURITY_KEYWORDS),
        # D63：论文改从顶会官网取，arXiv 每日抓取默认关闭（只用来按标题补摘要）
        "arxiv_enabled": False,
        "arxiv_max_results": 30,
        "venues_enabled": True,
        "venues_per_day": 3,
        "venues_new_slots": 2,
        "venues_explore_every": 3,
        "venues_rank_mode": "hybrid",
        "builders_enabled": True,
        "rss_feeds": [],
    }
    path = Path(home) / "sources.toml"
    if not path.is_file():
        return cfg
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    arxiv = data.get("arxiv", {}) if isinstance(data.get("arxiv"), dict) else {}
    builders = data.get("builders", {}) if isinstance(data.get("builders"), dict) else {}
    venues = data.get("venues", {}) if isinstance(data.get("venues"), dict) else {}
    rss = data.get("rss", {}) if isinstance(data.get("rss"), dict) else {}

    keywords = arxiv.get("keywords") or data.get("keywords")
    if isinstance(keywords, list) and keywords:
        cfg["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]
    if "max_results" in arxiv:
        cfg["arxiv_max_results"] = int(arxiv["max_results"])
    if "enabled" in arxiv:
        cfg["arxiv_enabled"] = bool(arxiv["enabled"])
    if "enabled" in venues:
        cfg["venues_enabled"] = bool(venues["enabled"])
    for key in ("per_day", "new_slots", "explore_every"):
        if key in venues:
            cfg[f"venues_{key}"] = max(0, int(venues[key]))
    if str(venues.get("rank_mode", "")) in ("keyword", "lexical", "hybrid"):
        cfg["venues_rank_mode"] = str(venues["rank_mode"])
    if "enabled" in builders:
        cfg["builders_enabled"] = bool(builders["enabled"])
    elif "builders_enabled" in data:
        cfg["builders_enabled"] = bool(data["builders_enabled"])
    feeds = rss.get("feeds") or data.get("rss_feeds")
    if isinstance(feeds, list):
        cfg["rss_feeds"] = [str(u).strip() for u in feeds if str(u).strip()]
    return cfg
