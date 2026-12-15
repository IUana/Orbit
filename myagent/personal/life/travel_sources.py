"""差旅数据源（D58）：火车（12306 MCP）、天气与地理编码（Open-Meteo）、景点 / 酒店（OpenStreetMap Overpass）。

都不需要 key，都只读。每个源只返回**代码裁过的固定字段**并限长，模型看不到原始响应；
拿不到就抛 `SourceError`，规划器把它写成“未查询（原因）”，不让模型编。
高德、飞常准等要 key 的服务没有接（12-09 决定），以后在 `mcp.toml` 里加服务、在这里加适配器。

实时房价（12-12）：调研了途牛 aigc-agents、FlyAI（飞猪）、hello-agents 第 13 章、TravelGenie 等，真实房价都来自
OTA 自家接口（要 key）；用免费地图数据的都是模型估价。所以这里只预留 `HotelPrices` 接口，默认“未接入”；
没有实时价时由规划器给代码算的参考区间（见 travel.py）。Bright Data 这类付费绕反爬的抓取不接。


网络请求都经 `Http`：可注入假的 fetch（测试离线），结果缓存 10 分钟；只在用户发起规划 / 修改时查，不轮询（不变量 12）。
"""
import asyncio
import inspect
import json
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta

from ..mcp_client import MCPClient, MCPError

UA = "MyAgent-PersonalAgent/0.1 (personal trip planner; read-only)"
FORECAST_DAYS = 16          # Open-Meteo 免费预报只到 16 天
MAX_TRAINS = 10
MAX_POIS = 12
MAX_HOTELS = 8
MAX_QUOTES = 8

OVERPASS = "https://overpass-api.de/api/interpreter"

WEATHER_CODES = {0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇", 51: "小毛毛雨", 53: "毛毛雨",
                 55: "毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨", 61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
                 71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪",
                 86: "强阵雪", 95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹"}
SEATS = {"business": "商务座", "first_class": "一等座", "second_class": "二等座", "soft_sleeper": "软卧",
         "hard_sleeper": "硬卧", "hard_seat": "硬座", "no_seat": "无座"}
POI_FILTERS = {
    "attraction": ('nwr["tourism"~"^(attraction|museum|gallery|viewpoint|zoo|theme_park)$"]["name"]', 10_000),
    "hotel": ('nwr["tourism"~"^(hotel|guest_house|hostel)$"]["name"]', 5_000),
}


class SourceError(Exception):
    """这个数据源这次拿不到：网络、超出预报范围、没配置……文本会写进行程的“未查询”说明。"""


def _clip(v, n: int):
    return v[:n] if isinstance(v, str) else v


def urllib_fetch(url: str, data: bytes | None = None, timeout: float = 45) -> str:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


class Http:
    """GET / POST JSON，带 10 分钟缓存。fetch(url, data) 可以是同步或 async，测试注入假的。"""

    def __init__(self, fetch=None, *, ttl: float = 600, now=time.monotonic, retry_delay: float = 2.0):
        self.fetch, self.ttl, self.now, self.retry_delay = fetch or urllib_fetch, ttl, now, retry_delay
        self.cache: dict[str, tuple[float, dict]] = {}

    async def json(self, url: str, data: bytes | None = None) -> dict:
        key = url + "\0" + (data or b"").decode()
        hit = self.cache.get(key)
        if hit and self.now() - hit[0] < self.ttl:
            return hit[1]
        for attempt in (1, 2):     # 公共 Overpass 偶尔 502：同一次规划里重试一次，不做定时重查
            try:
                if inspect.iscoroutinefunction(self.fetch):
                    text = await self.fetch(url, data)
                else:
                    text = await asyncio.to_thread(self.fetch, url, data)
                value = json.loads(text)
                break
            except Exception as e:
                if attempt == 2 or isinstance(e, json.JSONDecodeError):
                    raise SourceError(f"{type(e).__name__}: {str(e)[:80]}") from e
                await asyncio.sleep(self.retry_delay)
        self.cache[key] = (self.now(), value)
        return value


# ---------------- 天气（Open-Meteo） ----------------
async def geocode(http: Http, place: str) -> dict:
    d = await http.json("https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode(
        {"name": place, "count": 5, "language": "zh"}))
    rows = d.get("results") or []
    if not rows:
        raise SourceError(f"找不到地点“{place}”")
    best = next((r for r in rows if r.get("country_code") == "CN"), rows[0])   # 同名地点优先国内
    return {"name": _clip(best.get("name", place), 20), "admin": _clip(best.get("admin1") or "", 20),
            "lat": float(best["latitude"]), "lon": float(best["longitude"])}


async def weather(http: Http, geo: dict, start: date, days: int, today: date) -> list[dict]:
    if start > today + timedelta(days=FORECAST_DAYS - 1):
        raise SourceError(f"出发日期超出 {FORECAST_DAYS} 天预报范围，临近出发再看")
    d = await http.json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": geo["lat"], "longitude": geo["lon"], "timezone": "Asia/Shanghai", "forecast_days": FORECAST_DAYS,
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"}))
    daily = d.get("daily") or {}
    wanted = {(start + timedelta(days=i)).isoformat() for i in range(days)}
    out = []
    for i, day in enumerate(daily.get("time") or []):
        if day not in wanted:
            continue
        def pick(key):
            vals = daily.get(key) or []
            return vals[i] if i < len(vals) else None
        out.append({"date": day, "text": WEATHER_CODES.get(pick("weather_code"), "未知"),
                    "tmax": pick("temperature_2m_max"), "tmin": pick("temperature_2m_min"),
                    "rain": pick("precipitation_probability_max")})
    if not out:
        raise SourceError("预报里没有行程日期")
    return out


# ---------------- 景点 / 酒店（OpenStreetMap） ----------------
async def pois(http: Http, geo: dict, kind: str) -> list[dict]:
    """Overpass 按中心点半径查。国内 OSM 覆盖有限、名气大的地方不一定在前面：有 wikidata 的排前面。"""
    if kind not in POI_FILTERS:
        raise SourceError(f"不支持的类别 {kind}（attraction / hotel）")
    flt, radius = POI_FILTERS[kind]
    q = f'[out:json][timeout:40];{flt}(around:{radius},{geo["lat"]},{geo["lon"]});out center tags 80;'
    d = await http.json(OVERPASS, urllib.parse.urlencode({"data": q}).encode())
    seen, rows = set(), []
    for e in d.get("elements") or []:
        tags = e.get("tags") or {}
        name = (tags.get("name:zh") or tags.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        rows.append({"name": _clip(name, 30), "type": _clip(tags.get("tourism", ""), 20),
                     "opening_hours": _clip(tags.get("opening_hours"), 60), "stars": _clip(tags.get("stars"), 4),
                     "_rank": (0 if tags.get("wikidata") or tags.get("wikipedia") else 1,
                               0 if tags.get("opening_hours") else 1)})
    rows.sort(key=lambda r: r["_rank"])
    limit = MAX_HOTELS if kind == "hotel" else MAX_POIS
    out = [{k: v for k, v in r.items() if k != "_rank" and v is not None} for r in rows[:limit]]
    if not out:
        raise SourceError("OpenStreetMap 里附近没有收录")
    return out


# ---------------- 火车（12306 MCP） ----------------
def _hm(s: str) -> int:
    try:
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return -1


class Trains:
    """余票和票价各查一次（12306 的票价接口一次返回整条线路的所有车次），按车次号合并后裁字段。"""

    def __init__(self, client: MCPClient | None):
        self.client = client

    @property
    def available(self) -> bool:
        return self.client is not None and self.client.available

    async def search(self, from_city: str, to_city: str, day: date, *, after: str = "00:00", before: str = "24:00",
                     spread: bool = False) -> list[dict]:
        """after / before：出发时刻的范围。spread=True 时车次太多就在时段里均匀抽 10 趟，而不是只留最早的 10 趟
        （返程用：以前固定从 12:00 起取最早的 10 趟，晚上的车根本进不了候选，12-12 修）。"""

        if not self.available:
            raise SourceError("12306 查询服务没有启用")
        args = {"from_station": from_city[:12], "to_station": to_city[:12], "train_date": day.isoformat()}
        try:
            tickets = await self.client.call("query-tickets", args)
        except MCPError as e:
            raise SourceError(f"12306：{e}") from e
        if not isinstance(tickets, dict) or not tickets.get("success", True) or not tickets.get("trains"):
            raise SourceError(f"12306 没有查到 {from_city}→{to_city} {day:%m-%d} 的车次")
        try:
            prices = await self.client.call("query-ticket-price", args)
            price_by = {r.get("train_code"): r.get("prices") or {} for r in (prices or {}).get("data") or []}
        except MCPError:
            price_by = {}      # 票价查不到不影响车次，行程里写“票价未查询”
        out = []
        for t in tickets["trains"]:
            code = t.get("train_code") or t.get("train_no")   # 余票接口的 train_no 就是车次号；兼容两种写法
            dep = t.get("start_time", "")
            if _hm(dep) < _hm(after) or _hm(dep) > _hm(before):
                continue

            price = {}
            for k, v in (price_by.get(code) or {}).items():
                try:
                    price[_clip(k, 6)] = float(v)
                except (TypeError, ValueError):
                    pass
            out.append({"code": _clip(code, 8), "from": _clip(t.get("from_station", ""), 12),
                        "to": _clip(t.get("to_station", ""), 12), "depart": dep[:5], "arrive": t.get("arrive_time", "")[:5],
                        "duration": _clip(t.get("duration", ""), 8),
                        "seats": {SEATS[k]: _clip(str(v), 4) for k, v in (t.get("seats") or {}).items() if k in SEATS},
                        **({"price": price} if price else {})})
        out.sort(key=lambda r: _hm(r["depart"]))
        if not out:
            window = f"{after}–{before}" if before != "24:00" else f"{after} 之后"
            raise SourceError(f"{window}没有 {from_city}→{to_city} 的车次")
        if spread and len(out) > MAX_TRAINS:
            step = (len(out) - 1) / (MAX_TRAINS - 1)
            return [out[round(i * step)] for i in range(MAX_TRAINS)]
        return out[:MAX_TRAINS]


class HotelPrices:
    """实时房价适配器的接口（预留，12-12）。接 OTA（飞猪 MCP、途牛开放接口等）时继承它：

        class FliggyHotels(HotelPrices):
            name = "飞猪"
            available = True               # 有 key 才设成 True
            async def search(self, city, check_in, check_out) -> list[dict]:
                return [{"name": "...", "price": 388.0, "stars": "4"}]   # price = 每晚人民币

    返回值由 TravelSources.hotel_quotes 再裁一遍字段和条数，适配器不用管限长。只读，不下单（不变量 12）。"""
    name = "未接入"
    available = False

    async def search(self, city: str, check_in: date, check_out: date) -> list[dict]:
        raise SourceError("没有接入实时房价数据源（需要飞猪 / 途牛等 OTA 的 key）")


class TravelSources:
    """规划器用到的全部数据源。测试里换成离线的假实现（同样的方法名）。"""

    def __init__(self, http: Http, trains: Trains, hotel_prices: HotelPrices | None = None):
        self.http, self.trains = http, trains
        self.hotel_prices = hotel_prices or HotelPrices()

    @property
    def hotel_price_source(self) -> str:
        return self.hotel_prices.name

    async def hotel_quotes(self, city: str, check_in: date, check_out: date) -> list[dict]:
        if not self.hotel_prices.available:
            raise SourceError("没有接入实时房价数据源（需要飞猪 / 途牛等 OTA 的 key）")
        rows = await self.hotel_prices.search(city[:20], check_in, check_out)
        out = []
        for r in rows or []:
            try:
                price = float(r.get("price"))
            except (TypeError, ValueError, AttributeError):
                continue
            name = str(r.get("name") or "").strip()[:30]
            if name and price > 0:
                out.append({"name": name, "price": price, **({"stars": str(r["stars"])[:4]} if r.get("stars") else {})})
        if not out:
            raise SourceError(f"{self.hotel_prices.name} 没有返回可用的房价")
        return out[:MAX_QUOTES]


    @classmethod
    def default(cls, home, specs) -> "TravelSources":
        spec = specs.get("train12306")
        client = MCPClient(spec, home / "mcp_cwd") if spec is not None else None
        return cls(Http(), Trains(client))

    def connected(self):
        """一次规划里的火车查询共用一个 MCP 连接。"""
        if self.trains.available:
            return self.trains.client.connected()
        return _null_ctx()

    async def geocode(self, place: str) -> dict:
        return await geocode(self.http, place)

    async def weather(self, geo: dict, start: date, days: int, today: date) -> list[dict]:
        return await weather(self.http, geo, start, days, today)

    async def pois(self, geo: dict, kind: str) -> list[dict]:
        return await pois(self.http, geo, kind)

    async def train_search(self, from_city: str, to_city: str, day: date, after: str = "00:00", *,
                           before: str = "24:00", spread: bool = False) -> list[dict]:
        return await self.trains.search(from_city, to_city, day, after=after, before=before, spread=spread)


class _null_ctx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
