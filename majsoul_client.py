"""
雀魂 WebSocket 客户端（CN 服 maj-soul.com）
核心实现：连接网关 + 登录 + 玩家详情/对局记录 RPC。
修复说明：请求连接握手必须携带 platform="Web"(proto字段6)，否则网关返回错误码151。
本模块供 astrbot_plugin_tenhou_majsoul_watch 使用；HTTP 端点已被官方废弃（405），一律走 WS。

实测（2026-11 CN 服）：实时观战走 Lobby.fetchOBToken(uuid) 拿票，再连登录网关
同主机的 wss://route-N/ob（协议见 ms_live.open_observe）；createGameObserveAuth
一律 1216、fetchGameLiveInfo / fetchGameLiveLeftSegment 返回 error code 2，网页
客户端根本不调它们。fetchGameLiveList、fetchAccountState、fetchAccountInfo、
fetchGameRecord、fetchGameRecordList 正常可用。
注意 fetchGameRecordList 的请求只有 start/count/type，没有账号参数，返回的是
**当前登录账号自己**的记录，不能用来查别人。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import websockets

from astrbot.api import logger

from .broadcast import finish_text, now_hm, rank_rows, room_start_text
from .th_live import _ssl_ctx  # 与天凤共用同一份带完整证书校验的 TLS 上下文
from .koromo_stats import (STABLE_MODES, stable_level_display, match_tier)
from .ms.base import MSRPCChannel
from .ms.rpc import Lobby, Route
from .ms import protocol_pb2 as pb

GAME_URL = "https://game.maj-soul.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 雀魂牌谱屋（amae-koromo）公开 API，用于按昵称反查 account_id。
# 2026-11 实测：该接口已全面挂上 Cap.js 工作量证明，不带 cap token 一律
# 429 + "[x-cap-token-required] CAPTCHA required"（站点明说要爬就找作者要 key），
# 分片 1/2/4 也已不再解析，只剩 5 号分片且同样被拦。所以昵称反查改为
# 「官方 RPC 优先、牌谱屋兜底」，被拦时如实告诉用户改用 AID，
# 而不是把"被反爬"伪装成"查无此人"。
KOROMO_SHARDS = ("5", "1", "2", "4")
# 单分片瞬时故障（SSL EOF/超时/5xx）的重试次数与间隔。
# 实测 2026-12 起 1/2/4 号分片长期 502，只剩 5 号可用且频繁 SSL EOF/超时；
# 单次失败就换分片等于白丢数据，所以先在原分片重试再换下一个。
KOROMO_RETRY = 2
KOROMO_RETRY_WAIT = 0.4
KOROMO_SEARCH_TPL = "https://{sh}-data.amae-koromo.com/api/v2/{pl}/search_player/"
# 牌谱屋统计接口（匿名可用，2026-11 实测三个分片都通；只有 player_records 要 token）
# mode 必须可指定：安定段位与场次要按「单一场」的统计数据算（牌谱屋前端选中一个
# mode 才显示安定/场次）。用多场混合数据套单一场常量会把金/王座的高得点混进来，
# 曾把玉场 -1.83 算成 3.4；把各场场次累加，曾把玉场 29 战说成 277 战。
# 组合口径现在只用于五率/段位，不用于安定和场次。
KOROMO_MODE_ALL = "16.12.15.11.9.8"
KOROMO_STATS_TPL = (
    "https://{sh}-data.amae-koromo.com/api/v2/{pl}/{ep}/"
    "{pid}/0/{ts}?mode={mode}&tag={tag}"
)

# 牌谱屋 GameMode（SAPikachu/amae-koromo src/data/types/gameMode.ts，2026-11 核对）：
#   四人：金东=8 金=9 玉东=11 玉=12 王座东=15 王座=16
#   三人：三金东=21 三金=22 三玉东=23 三玉=24 三王座东=25 三王座=26
# 东风战和半庄战在牌谱屋是两个不同 mode（东的编号与同段位半庄不同），不能只按
# 段位取；牌谱屋也不收录银/铜/初心，这几场没有牌谱屋统计。
SAPK_THREE_MODES = frozenset({21, 22, 23, 24, 25, 26})
# 安定段位按当前场自己的 GameMode 算（玉/王座、东风版、三麻玉/王座各有 delta）。
# 不能拿不同场凑：三麻用 RANK_DELTA_3、基准 35000，套四人常量会算错。
SAPK_STABLE_MODES = STABLE_MODES
# 三人的多场组合（五率/段位回退用；四人对应 KOROMO_MODE_ALL）
KOROMO_MODE_ALL_3 = "21.22.23.24.25.26"


def sapk_field_mode(field: str) -> int:
    """对局场名（如"四南玉"/"三東玉"）→ 牌谱屋 GameMode；无对应统计返回 0。

    场名由 _MS_MODE_LABEL 的"四東/四南/三東/三南"加段位场拼成。三麻以"三"开头，
    东风以"東/东"出现判定；比赛场名不带这两者，会落到 0（不显示牌谱屋场次）。
    「天外有天」同样落到 0：牌谱屋尚未收录该模式，不能套王座场的安定/五率常量。
    """
    f = (field or "").strip()
    three = f.startswith("三")
    east = "東" in f or "东" in f
    if "王座" in f:
        if three:
            return 25 if east else 26
        return 15 if east else 16
    if "玉" in f:
        if three:
            return 23 if east else 24
        return 11 if east else 12
    if "金" in f:
        if three:
            return 21 if east else 22
        return 8 if east else 9
    return 0

# 牌谱屋最近一次被反爬拦下的原因（空串 = 没被拦过）
_KOROMO_BLOCKED = ""
# 牌谱屋 cap token（配置里填了才会带 x-cap-token；留空 = 走不通昵称反查）
_KOROMO_TOKEN = ""
# 官方昵称搜索不可用只警告一次，免得每查一个昵称刷一条
_SEARCH_RPC_WARNED = False

# 播报显示增强配置（由插件 display 分组注入；默认保持原行为）
_RATE_SOURCE: str = "majsoul"        # "majsoul" | "sapk"
_TIERS: list = []                    # 安定标签，元素 {"min","max","label"}
_TIER_LABELS: bool = False           # 安定标签开关
_SANHAOYI_IMAGE: bool = False        # 雀豪彩蛋开关
_POINT_RULES: list = []              # 大牌自定义文案规则


def set_koromo_token(token: str) -> None:
    """由插件配置注入牌谱屋访问凭证（留空表示没有，匿名查询照常可用）。"""
    global _KOROMO_TOKEN
    _KOROMO_TOKEN = (token or "").strip()


def set_display_config(rate_source: str, tiers, sanhaoyi_image: bool,
                       point_rules, tier_labels: bool = True) -> None:
    """由插件 display 分组注入播报增强配置。

    tiers / point_rules 支持两种形态：
      - WebUI template_list 的 list[dict]，元素带 __template_key，值为字符串；
      - 旧版手填 JSON 字符串（兼容已升级但未重存配置的用户）。
    统一归一化成 {"min": float|None, "max": float|None, ...}；空字符串按不限处理。
    """
    global _RATE_SOURCE, _TIERS, _SANHAOYI_IMAGE, _POINT_RULES, _TIER_LABELS
    src = str(rate_source or "").strip().lower()
    # koromo 是旧配置值，继续识别；对外文案统一用 sapk
    _RATE_SOURCE = "sapk" if src in ("sapk", "koromo") else "majsoul"

    def _norm_num(v):
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _parse_rules(v):
        if isinstance(v, str) and v.strip():
            try:
                v = json.loads(v)
            except (ValueError, TypeError):
                return []
        if not isinstance(v, list):
            return []
        out = []
        for item in v:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            row.pop("__template_key", None)
            if "min" in row:
                row["min"] = _norm_num(row.get("min"))
            if "max" in row:
                row["max"] = _norm_num(row.get("max"))
            out.append(row)
        return out

    _TIERS = _parse_rules(tiers)
    _POINT_RULES = _parse_rules(point_rules)
    _SANHAOYI_IMAGE = bool(sanhaoyi_image)
    _TIER_LABELS = bool(tier_labels)


def _warn_search_once(msg: str) -> None:
    global _SEARCH_RPC_WARNED
    if not _SEARCH_RPC_WARNED:
        _SEARCH_RPC_WARNED = True
        logger.warning(f"[ms] 官方昵称搜索不可用（昵称反查只剩牌谱屋/AID）: {msg}")


def koromo_blocked_reason() -> str:
    """牌谱屋被反爬拦下的原因（空串 = 可用或还没探测过）。"""
    return _KOROMO_BLOCKED

# fetchGameLiveList 的 filter_id 实测分布（2026-11 CN 服，取满 100 条样本统计人数与玩家段位）：
#   208/209 四人 雀杰~雀豪   211/212 四人 雀豪~雀圣   216 四人 雀圣以上
#   221/222/223/224 三人 初心~雀圣   226 三人 雀杰~雀圣
# 其余 101/102 与 201-227 中的多数值当前恒为空。保留全量遍历以覆盖冷门场，
# 但结果会按 filter_id 记录场信息，不再依赖 GameConfig.category。
LIVE_MODE_IDS = [101, 102] + list(range(201, 229)) + [301, 302, 303, 304]
# 新场探测区（2026-12-23「天外有天」启航季起）：不在旧 201~228 内的 filter_id。
# 低频探测（每 10 分钟一轮），一旦某 fid 返回了对局就自动激活进常驻扫描，
# 不盲目把每轮请求数翻倍，也不会漏掉官方新增的段位场。
EXTRA_LIVE_MODE_IDS = list(range(229, 241))
EXTRA_PROBE_INTERVAL = 600.0

# 「天外有天」(魂天段位专属新场，MR 积分体系) 的精确锚定表。
# 2026-12-23 12 时（启航季开赛首日）CN 服实测：
#   filter_id 302 → 四南天外有天  mode.mode=2  meta.mode_id=502  （32 行，全桌魂天）
#   filter_id 304 → 三南天外有天  mode.mode=12 meta.mode_id=504  （17 行，全桌魂天）
#   filter_id 301/303 请求不报 code 8（有效 filter）但当时无对局，按同组序列
#   推断为四東/三東天外有天（mode_id 501/503）。
#   filter_id 300、305-308 均报 code 8（无效），可见该场 filter 区间为 301-304。
TIANWAI_FIDS: frozenset[int] = frozenset({301, 302, 303, 304})
TIANWAI_MODE_IDS: frozenset[int] = frozenset({501, 502, 503, 504})

# filter_id → 段位场。live list 是按场请求的，请求参数就是场身份，比拿各家段位
# 猜可靠（段位房允许相邻段位同桌：玉之间坐满四个雀豪，按段位推断会念成金之间，
# 实测踩过）。依据：
#   212 —— 网页客户端"玉之间 四人南"页面自己发的 fetchGameLiveList 就是 212，
#          且该场每行 GameConfig.meta.mode_id=12（= filter_id-200），216 同理为 16
#   208/209/211/216 —— 各取 100 行样本统计段位：208/209 雀杰~雀豪，211/212 雀豪~雀圣，
#          216 雀圣以上，对应金/玉/王座
# 三人场和银之间还没锚定，落回按段位推断。
MS_LIVE_FID_FIELD = {208: "金", 209: "金", 211: "玉", 212: "玉", 216: "王座"}


def _http_json(url: str, timeout: float = 8.0):
    """简单的 GET + JSON 解析，带超时，供牌谱屋等公开接口使用。"""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if _KOROMO_TOKEN:
        headers["x-cap-token"] = _KOROMO_TOKEN
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body)


def _koromo_get(url: str, timeout: float = 8.0):
    """牌谱屋 GET，瞬时故障原地重试；404/429 不重试直接抛出。

    404 表示"这个 mode 没数据"，429 是反爬限流，重试都没意义；
    SSL EOF、连接重置、超时、5xx 属于分片抖动，重试一次通常就通了。
    """
    last: Optional[Exception] = None
    for attempt in range(KOROMO_RETRY + 1):
        try:
            return _http_json(url, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (404, 429):
                raise
            last = e
        except Exception as e:
            last = e
        if attempt < KOROMO_RETRY:
            time.sleep(KOROMO_RETRY_WAIT * (attempt + 1))
    assert last is not None
    raise last


def _koromo_search_player(pl: str, nickname: str) -> list:
    """牌谱屋按昵称搜索（pl=pl4/pl3），逐个分片试，命中即返回。

    分片域名会轮换，单个分片挂了属常态，全部失败才返回 []。
    429 / x-cap-token-required 会记进 _KOROMO_BLOCKED，供上层给出准确提示。
    """
    global _KOROMO_BLOCKED
    quoted = urllib.parse.quote(nickname)
    for shard in KOROMO_SHARDS:
        try:
            items = _koromo_get(KOROMO_SEARCH_TPL.format(sh=shard, pl=pl) + quoted)
            _KOROMO_BLOCKED = ""
            return items or []
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            if e.code == 429 or "cap-token" in detail:
                _KOROMO_BLOCKED = (
                    "牌谱屋对当前网络出口限流，HTTP 429 x-cap-token-required")
                logger.debug(f"[koromo] 被反爬拦下: {detail[:120]}")
            else:
                logger.debug(f"[koromo] 分片 {shard} HTTP {e.code}: {detail[:120]}")
        except Exception as e:
            logger.debug(f"[koromo] 分片 {shard} 查询失败: {e}")
    return []


# 昵称 → 牌谱屋 pid 的成功结果缓存（TTL 1 小时）：同一个玩家不同 mode/场次
# 复用，不必每次播报都重新 search_player（search 接口现在只剩 5 号分片可用且易抖）。
# 只缓存成功结果，没搜到不缓存，下次还会再试。
_KOROMO_PID_TTL = 3600.0
_koromo_pid_cache: dict = {}


def _koromo_pid(nickname: str, pl: str = "pl4") -> Optional[int]:
    """牌谱屋按昵称精确反查 ID（pl4 四人 / pl3 三人）；重名/失败返回 None。

    播报里的座位是游戏内昵称，取精确匹配的那条；pl3/pl4 的 id 是同一个账号 ID，
    默认走 pl4，三麻对局用 pl3（只打三麻的号在 pl4 下可能搜不到）。
    成功结果按 (pl, 昵称) 缓存 1 小时，避免每场播报重复搜同一批人。
    """
    key = f"{pl}|{nickname}"
    now = time.time()
    hit = _koromo_pid_cache.get(key)
    if hit and now - hit[0] < _KOROMO_PID_TTL:
        return hit[1]
    for item in _koromo_search_player(pl, nickname) or []:
        if item.get("nickname") == nickname and item.get("id"):
            try:
                pid = int(item["id"])
            except (TypeError, ValueError):
                return None
            if len(_koromo_pid_cache) > 1024:
                _koromo_pid_cache.clear()
            _koromo_pid_cache[key] = (now, pid)
            return pid
    return None


def _koromo_stats(pid: int, ep: str = "player_stats",
                  mode: str = KOROMO_MODE_ALL, pl: str = "pl4") -> Optional[dict]:
    """拉牌谱屋统计（匿名可用），逐个分片试。

    ep = player_stats（场数/顺位/段位）或 player_extended_stats（和铳副立）。
    pl = pl4（四人）/ pl3（三人）：三麻的 mode 是 21-26，用 pl4 查一律 404。
    mode 默认多场组合（给五率用）；取场次/算安定必须传单一 mode。
    返回 data 字典；{} 表示牌谱屋明确没有这份数据（404/空体），
    None 表示全部分片都请求失败（网络/5xx），调用方据此区分"没打过"和"没查到"。
    tag 按小时、ts 按毫秒，和牌谱屋前端一致。
    """
    ts = int(time.time() * 1000)
    tag = int(time.time() // 3600)
    answered = False          # 是否收到过"明确没有数据"的答复（404 / 空体）
    for shard in KOROMO_SHARDS:
        url = KOROMO_STATS_TPL.format(sh=shard, pl=pl, ep=ep,
                                      pid=pid, ts=ts, tag=tag, mode=mode)
        try:
            data = _koromo_get(url, timeout=10)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                answered = True
            logger.debug(f"[koromo] {ep} 分片 {shard} HTTP {e.code}")
            continue
        except Exception as e:
            logger.debug(f"[koromo] {ep} 分片 {shard} 失败: {e}")
            continue
        inner = data.get("data", data) if isinstance(data, dict) else data
        if isinstance(inner, dict) and inner:
            return inner
        # HTTP 200 但 body 为空：可能是分片抽风返回了空壳，继续试下一个分片，
        # 不能当成"查无此人"直接返回 {}（以前会在这里提前结束，白丢后面的分片）
        answered = True
        logger.debug(f"[koromo] {ep} 分片 {shard} 返回空数据")
    # 有分片正常答了"没数据" → {}；全是网络/5xx 故障 → None（调用方别当没打过）
    return {} if answered else None


def _koromo_extended_rate(stats: dict) -> str:
    """牌谱屋扩展统计 → `顺2.38 和22.66% 铳12.09% 副32.95% 立17.91%`。

    字段取 player_extended_stats：和牌率/放铳率/副露率/立直率；顺位用
    player_stats 的 avg_rank（顺位均值，与雀魂"顺"同口径）。取不到就不写那列。
    """
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out = []
    avg = num(stats.get("avg_rank"))
    if avg is not None:
        out.append(f"顺{avg:.2f}")
    for key, mark in (("和牌率", "和"), ("放铳率", "铳"),
                      ("副露率", "副"), ("立直率", "立")):
        v = num(stats.get(key))
        if v is not None:
            # 牌谱屋返回的是小数比率（0.2257），要 ×100 才是百分数
            out.append(f"{mark}{v * 100:.2f}%")
    return " ".join(out)


_RATE_FIELDS = ("顺", "和", "铳", "副", "立")


def _rate_fields(text: str) -> dict:
    """把 `顺2.38 和21.5% …` 拆成 {'顺': '顺2.38', …}，认不出的片段丢掉。"""
    out = {}
    for tok in str(text or "").split():
        for k in _RATE_FIELDS:
            if tok.startswith(k):
                out[k] = tok
                break
    return out


def merge_koromo_rates(koromo_text: str, fallback_text: str) -> str:
    """五率合并：牌谱屋拿到的项优先，缺的项才用雀魂 fallback 补齐。

    牌谱屋的顺位（player_stats）和和铳副立（player_extended_stats）是两个端点，
    常见一个通一个挂（实测 extended SSL EOF 时只剩 `顺2.38`）。以前整段替换
    会把雀魂完整的五率冲掉；这里逐项合并，既保持牌谱屋优先，又不让残缺数据上屏。
    """
    primary = _rate_fields(koromo_text)
    backup = _rate_fields(fallback_text)
    merged = (primary.get(k) or backup.get(k) for k in _RATE_FIELDS)
    return " ".join(p for p in merged if p)


# 段位编码规则（新）：level.id = mode*10000 + tier*100 + star
#   mode: 1=四人, 2=三人   tier: 1=初心 2=雀士 3=雀杰 4=雀豪 5=雀圣 6=魂天 7=魂天N
# 实测：10503=雀圣三(四人) 20301=雀杰一(三人) 10719=魂天19(四人) 20720=魂天20(三人)
_LEVEL_TIER = {1: "初心", 2: "雀士", 3: "雀杰", 4: "雀豪", 5: "雀圣", 6: "魂天"}
# (tier, star) → 升段所需PT（升级线）。四人/三人都用这张表：实测 70 个活选手里
# 14 个 level.id（含 2xxxx 三人）的分数最高值都没有越过表内线，未见反例。
_LEVEL_UP = {
    (1, 1): 20, (1, 2): 80, (1, 3): 200,
    (2, 1): 600, (2, 2): 800, (2, 3): 1000,
    (3, 1): 1200, (3, 2): 1400, (3, 3): 2000,
    (4, 1): 2800, (4, 2): 3200, (4, 3): 3600,
    (5, 1): 4000, (5, 2): 6000, (5, 3): 9000,
}
_CN_NUM = {1: "一", 2: "二", 3: "三"}


def ms_rank_name(level_id: int) -> str:
    """level.id → 中文段位名，如 10503 → 雀圣三、10719 → 魂天19。"""
    if not level_id:
        return "未知"
    tier = (level_id // 100) % 100
    star = level_id % 100
    if tier == 7:
        # 星数用阿拉伯数字：实测到 19、20，_CN_NUM 只有一二三
        return f"魂天{star}"
    base = _LEVEL_TIER.get(tier)
    if not base:
        return f"未知({level_id})"
    if tier == 6:  # 魂天无星
        return "魂天"
    star_cn = _CN_NUM.get(star, str(star))
    return f"{base}{star_cn}"


def ms_level_up(level_id: int) -> int:
    """升段所需PT；0 表示魂天/魂天N 没有升段线。"""
    if not level_id:
        return 0
    tier = (level_id // 100) % 100
    star = level_id % 100
    if tier == 6:
        return 0
    return _LEVEL_UP.get((tier, star), 0)

# GameConfig.mode.mode 实测值：1=四東 2=四南 11=三東 12=三南。
# 注意 GameConfig.category 在 live head 里恒为 2，不能用来判场，
# 旧的 MS_CATEGORY(category) 因此把几乎所有局都念成"四南銀"。
_MS_MODE_LABEL = {1: "四東", 2: "四南", 11: "三東", 12: "三南"}


def ms_game_is_three(mode: int, player_count: int) -> bool:
    """这场是三麻还是四麻：GameConfig.mode.mode 为准，缺失时按人数。

    比赛场既有四人赛也有三人赛，不能因为是比赛场就一律取三麻段位。
    """
    if mode in (1, 2, 11, 12):
        return mode in (11, 12)
    return player_count == 3


# GameConfig.meta.mode_id → 段位场。mode_id 就是雀魂/牌谱屋的 GameMode：
#   四人：金东8 金9 玉东11 玉12 王座东15 王座16
#   三人：三金东21 三金22 三玉东23 三玉24 三王座东25 三王座26
# 四人的 12/16 已由网页客户端请求参数实测锚定；其余按 GameMode 枚举对齐。
# 三麻 221-226 不在 filter 表里，正是靠这张表读出"金/玉/王座"——否则会落到
# 段位推断，把三麻玉之间（坐满雀豪）念成金之间。
_MS_MODE_ID_FIELD = {
    8: "金", 9: "金", 11: "玉", 12: "玉", 15: "王座", 16: "王座",
    21: "金", 22: "金", 23: "玉", 24: "玉", 25: "王座", 26: "王座",
}


def ms_field_by_tiers(tiers: list[int]) -> str:
    """末位方案：由房内最高段位推断场名。

    实测抽样（CN 服 live list，各 filter_id 100 局）：
      最高≤雀士→银场；雀杰~雀豪→金场；雀圣→玉场；魂天及以上→王座场。
    段位房允许相邻段位同桌，所以这一条会错判：玉之间坐满四个雀豪时最高段位
    只到雀豪，会被念成金之间——能用请求参数或 mode_id 时别用它。
    """
    hi = max([t for t in tiers if t], default=0)
    if hi == 0:
        return ""
    if hi <= 2:
        return "银"
    if hi <= 4:
        return "金"
    if hi == 5:
        return "玉"
    return "王座"


def ms_field_name(tiers: list[int], mode_id: int = 0, filter_id: int = 0) -> str:
    """段位场场名：服务端给的场身份（请求参数 / mode_id）优先，段位推断兜底。

    天外有天是魂天专属的段位场（MR 积分），不沿用王座 PT 口径：
      1. 锚定表命中的 filter_id / mode_id 直接认定；
      2. 未锚定时，若 mode_id 不在已知金/玉/王座表内且全桌都是魂天（tier>=6），
         也按天外有天识别——避免把新场误念成「王座」（ms_field_by_tiers 的兜底）。
    """
    if filter_id in TIANWAI_FIDS or mode_id in TIANWAI_MODE_IDS:
        return "天外有天"
    known = MS_LIVE_FID_FIELD.get(filter_id) or _MS_MODE_ID_FIELD.get(mode_id)
    if known:
        return known
    if mode_id and tiers and all(t >= 6 for t in tiers):
        return "天外有天"
    return ms_field_by_tiers(tiers)


def ms_room_name(game_config, tiers: list[int], filter_id: int = 0) -> str:
    """GameConfig + 玩家段位 + 请求的 filter_id → '四南金' 风格的场名。"""
    mode, mode_id = "", 0
    if game_config is not None:
        mode = _MS_MODE_LABEL.get(game_config.mode.mode, "")
        mode_id = game_config.meta.mode_id
    field = ms_field_name(tiers, mode_id, filter_id)
    label = f"{mode}{field}"
    return label or "未知场"


def ms_field_label(field: str) -> str:
    """播报里那一栏的场名：比赛场的名字自带"雀魂"，别再叠一个前缀。"""
    f = (field or "").strip() or "未知场"
    return f if f.startswith("雀魂") else f"雀魂 {f}"


def ms_final_point(p) -> int:
    """GameEndResult.PlayerItem 的终局绝对点数，服务端放在 part_point_1/2 里。

    实测（2026-11 CN，比赛场/段位场各几场对过牌谱末局）绝对点数 − total_point
    = 10000×名次，即 total_point 还叠了顺位奖励，拿它当点数会播出不可能的负数。
    """
    return int(p.part_point_1) + int(p.part_point_2)


def ms_short_id(uuid_str: str) -> str:
    """雀魂那场的四位码，带 m 前缀（mahjong soul）。

    前缀是为了和天凤码彻底分家：两边都取 md5 前 4 位时同一个码可能同时属于
    一局天凤、一局雀魂，wg 只能猜一边（实测 wg b970 被天凤那局截走）。加上 m
    之后 `wg m3f9a` 只可能是雀魂、`wg a1b2` 只可能是天凤，指令不用再查两边。
    """
    return "m" + hashlib.md5(uuid_str.encode()).hexdigest()[:4]


def ms_contest_label(name: str) -> str:
    """比赛全名太长（实测 40+ 字），播报里只用段位组那一段。"""
    label = ((name or "").split(" ", 1)[0] or name or "").strip()
    return label[:14]


def ms_record_row(head, contest: str = "") -> dict:
    """GameRecordHead / RecordGame → 跟踪列表用的一行（已终局的对局）。

    比赛牌谱的 RecordGame 与 fetchGameRecord 的 head 字段一致，两处共用。
    """
    acc = {a.seat: a for a in head.accounts}
    cfg = head.config if head.HasField("config") else None
    mode = cfg.mode.mode if cfg is not None and cfg.HasField("mode") else 0
    three = ms_game_is_three(mode, len(acc))
    tiers = []
    players = []
    for seat in sorted(acc):
        a = acc[seat]
        # 三麻比赛取 level3，四麻比赛取 level，和 live 行同一口径
        lvl_id = a.level3.id if three and a.HasField("level3") else 0
        if not lvl_id:
            lvl_id = a.level.id if a.HasField("level") else 0
        tiers.append(lvl_id // 100 % 100)
        players.append({
            "seat": seat,
            "account_id": a.account_id or 0,
            "nickname": a.nickname or "",
            "level": lvl_id,
            "rank": ms_rank_name(lvl_id),
        })
    row = {
        "uuid": head.uuid,
        "start_time": head.start_time,
        "end_time": head.end_time,
        "category": cfg.category if cfg is not None else 0,
        "mode": mode,
        "field": contest or ms_room_name(cfg, tiers),
        "players": players,
        "three": three,
    }
    if contest:
        row["contest"] = contest
    return row


# type_url 末段 → 归一化类型名。
# 雀魂的 action_data 有两种包装：牌谱里是 .lq.Record*，实时流里是 .lq.Action*，
# 两者字段布局一致。统一归一化到 Record*，调用方只需比较一种名字。
_TWIN_MAP = {}
for _n in dir(pb):
    if _n.startswith("Record"):
        _TWIN_MAP.setdefault("Action" + _n[6:], _n)
        _TWIN_MAP.setdefault(_n, _n)
    elif _n.startswith("Action"):
        _TWIN_MAP.setdefault(_n, _n)
_TWIN_MAP.setdefault("GameEnd", "GameEnd")
_TWIN_MAP.setdefault("GameDetailRecords", "GameDetailRecords")


def decode_action_data(data: bytes):
    """解码一段 action_data/result，返回 (type_name, message)。

    只认 Any 的 type_url，不再用"逐类型试解析"的启发式：
    protobuf 会把不匹配的字段当作 unknown field 照样解析成功，
    实测把 .lq.RecordBaBei 误判成 GameEnd，直接污染【对局完成】的分数。
    """
    from google.protobuf import any_pb2
    if not data:
        return None, None
    try:
        a = any_pb2.Any()
        a.MergeFromString(data)
        base = a.type_url.split(".")[-1] if a.type_url else ""
    except Exception:
        return None, None
    if not base or not a.value:
        return None, None
    norm = _TWIN_MAP.get(base, base)
    cls = getattr(pb, base, None) or getattr(pb, norm, None)
    if cls is None:
        logger.debug(f"[ms] 未知 action 类型: {base}")
        return None, None
    try:
        m = cls()
        m.MergeFromString(a.value)
    except Exception as e:
        logger.debug(f"[ms] {base} 解析失败: {e}")
        return None, None
    return norm, m


def ms_pt_text(rank: str, pt) -> str:
    """魂天N 的点数除 100 留一位小数（客户端真值 880→8.8、1050→10.5），其余原样。"""
    name = str(rank)
    if name.startswith("魂天") and name != "魂天":
        try:
            return f"{int(pt) / 100:.1f}"
        except (TypeError, ValueError):
            pass
    return str(pt)


def ms_mr_value(raw) -> int:
    """协议里的 MR 是千分之一单位（1500000 = 1500），换成四位整数显示。

    1500 为初始分；1500775 → 1501、1499906 → 1500，四舍五入到整数。
    """
    try:
        v = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    return (v + 500) // 1000


def ms_peak_mr_entries(items) -> list:
    """PeakMrItem / Account.PeakMrEntry 列表 → [{category, season_id, mr, rank, game_count}]。

    天外有天（魂天专属段位场，MR 积分体系）每个赛季/模式各记一项 MR。客户端
    4.0.52 协议起，Account.peak_mr_list、PlayerGameView.peak_mr_list、
    GameMetaData.peak_mr_list（后者带 account_id）都带这份数据；mr 为 0 的条目
    保留原样，由 ms_pick_mr 挑当前赛季那条时跳过。
    """
    out = []
    for it in items or []:
        try:
            out.append({
                "category": int(getattr(it, "category", 0) or 0),
                "season_id": int(getattr(it, "season_id", 0) or 0),
                "mr": ms_mr_value(getattr(it, "mr", 0)),
                "rank": int(getattr(it, "rank", 0) or 0),
                "game_count": int(getattr(it, "game_count", 0) or 0),
            })
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def ms_pick_mr(entries, category=None, season_id=None):
    """从 MR 列表挑当前天外有天赛季那一条（category/season 对齐；缺省取最新赛季）。"""
    cand = [e for e in (entries or []) if e.get("mr")]
    if not cand:
        return None
    if category:
        hit = [e for e in cand if e.get("category") == category]
        if hit:
            cand = hit
    if season_id:
        hit = [e for e in cand if e.get("season_id") == season_id]
        if hit:
            cand = hit
    return max(cand, key=lambda e: (e.get("season_id") or 0, e.get("mr") or 0))


def ms_mr_text(final_mr, origin_mr) -> str:
    """终局括号里的 MR：`MR 1512 +12`；服务端没给 MR（非天外有天场）返回空串。

    入参是协议原始值（千分之一），这里统一换算成四位整数再算差值。
    不写成 `MR 1512(+12)`：终局那行本来就有外层括号（`名字 45200(MR 1512 +12)`），
    内外两层括号会让播报解析（_SCORE_LINE_RE / 定制模板的行解析）对不上括号。
    """
    fm = ms_mr_value(final_mr)
    om = ms_mr_value(origin_mr)
    if fm <= 0:
        return ""
    if om <= 0 or om == fm:
        return f"MR {fm}"
    d = fm - om
    return f"MR {fm} {'+' if d > 0 else ''}{d}"


def ms_level_text(rank: str, pt, max_pt) -> str:
    """雀魂座位那一列：`雀杰一 603/1200`。

    分母是 ms_level_up() 那张本地升段上限表给的数（服务端不下发 next_score）；
    魂天/魂天N 表里是 0，没有上限可写就只报点数。段位查不到就整列空着，
    宁可少一列也不编一个段位。
    """
    if not rank or rank in ("未知", "?"):
        return ""
    if pt is None:
        return rank
    try:
        score = int(pt)
    except (TypeError, ValueError):
        return rank
    try:
        cap = int(max_pt or 0)
    except (TypeError, ValueError):
        cap = 0
    text = ms_pt_text(rank, score)
    return f"{rank} {text}/{cap}" if cap > 0 else f"{rank} {text}"


# AccountStatisticByGameMode.round_end 的 type：协议里只有 uint32，官方 liqi.proto
# 同样没有枚举。2/3/4 这三个是 2026-11 拿一个账号的资料界面真值逐项锚死的：
# 界面「和了巡數」「平均打點」都等于 xun_count_sum / dadian_sum 除以和了次数，
# 只有 type2+type3 当分母时这两条和「和牌率」「自摸率」四项同时精确吻合
# （928 场那一档：25.15% / 30.94% / 11.80 / 5532 / 11.80 全对）。
# 剩下 0/1/5 是流局与他家和了的三种收场，六个 sum 恰等于总手数，但这三个
# 没有独立锚能一一定死，播报用不到，就不猜。
MS_END_TSUMO = 2
MS_END_RON = 3
MS_END_DEALIN = 4


def ms_rate_text(gm: dict) -> str:
    """雀魂那五个率：`顺2.35 和25.15% 铳11.80% 副37.69% 立17.41%`。

    口径逐项对齐个人资料界面：平均顺位取 game_final_position 名次分布加权，
    和了率 = (自摸 type2 + 点和 type3)/总手数，放铳率 = type4/总手数，
    副露率和立直率各自除以总手数。
    这一档一场没打过（总手数 0）就整段空着，不拿别的场兜底。
    """
    n = int(gm.get("round_count_sum") or 0)
    if n <= 0:
        return ""
    ends = {int(e.get("type") or 0): int(e.get("sum") or 0)
            for e in gm.get("round_end") or []}
    pos = [int(v) for v in gm.get("game_final_position") or []]
    bits = []
    if sum(pos):
        avg = sum((i + 1) * v for i, v in enumerate(pos)) / sum(pos)
        bits.append(f"顺{avg:.2f}")
    hu = ends.get(MS_END_TSUMO, 0) + ends.get(MS_END_RON, 0)
    if hu:
        bits.append(f"和{hu / n * 100:.2f}%")
    bits.append(f"铳{ends.get(MS_END_DEALIN, 0) / n * 100:.2f}%")
    bits.append(f"副{int(gm.get('ming_count_sum') or 0) / n * 100:.2f}%")
    bits.append(f"立{int(gm.get('liqi_count_sum') or 0) / n * 100:.2f}%")
    return " ".join(bits)


def ms_format_pt(stats: dict) -> str:
    """把 player_stats 返回的 dict 格式化成给人看的文本。

    四人(level) 与三人(level3) 段位、PT 分开显示。
    上限为 0（魂天/魂天N）时不写分母，与座位列同口径。
    stats 结构: nickname, rank/pt/max_pt(四人), rank3/pt3/max_pt3(三人)
    """
    nick = stats.get("nickname", "?")

    # 四人
    rank = stats.get("rank", "?")
    pt = stats.get("pt", 0)
    max_pt = stats.get("max_pt", 0)

    # 三人
    rank3 = stats.get("rank3")
    pt3 = stats.get("pt3")
    max_pt3 = stats.get("max_pt3")

    text = f"{rank} {ms_pt_text(rank, pt)}"
    if max_pt != 0:
        text += f"/{max_pt}"
    if rank3 and rank3 != "未知":
        # 同时有三人数据
        text += f"\n{rank3} {ms_pt_text(rank3, pt3)}"
        if max_pt3 != 0:
            text += f"/{max_pt3}"

    # 天外有天 MR（魂天专属段位场，协议 peak_mr_list）
    mr_hit = ms_pick_mr(stats.get("peak_mr"))
    if mr_hit and mr_hit.get("mr"):
        text += f"\nMR {mr_hit['mr']}"

    return f"{nick}\n{text}"


class MSRpcError(RuntimeError):
    """服务器返回了非 0 的 error.code。旧版一律忽略，导致上层只看到空结果。

    Error 里除 code 外还带 u32_params/str_params/json_param——这些才是服务端
    对"为什么不给读"的说明，只报 code 分不清到底是权限问题还是时机问题。
    """

    def __init__(self, method: str, code: int, params: str = ""):
        super().__init__(f"{method} 被服务器拒绝 (code={code}"
                         + (f", {params}" if params else "") + ")")
        self.method = method
        self.code = code
        self.params = params


def _check_error(res, method: str) -> None:
    err = getattr(res, "error", None)
    code = getattr(err, "code", 0) if err is not None else 0
    if code:
        raise MSRpcError(method, code, _error_params(err))


def _error_params(err) -> str:
    """Error 的附加参数，压成一行短文本；取不到就空串。"""
    if err is None:
        return ""
    parts = []
    try:
        if err.u32_params:
            parts.append("u32=" + ",".join(str(v) for v in err.u32_params[:4]))
        if err.str_params:
            parts.append("str=" + ",".join(
                str(v)[:24] for v in err.str_params[:4]))
        if err.json_param:
            parts.append("json=" + str(err.json_param)[:120])
    except Exception:
        pass
    return " ".join(parts)


class MahjongSoulClient:
    """WebSocket 登录 + RPC 查询客户端。线程安全（内部单事件循环）。

    连接层实测（2026-11 CN 服）：网关连接会空闲断开，旧版没有任何重连，
    容器挂几小时后所有 RPC 只剩超时且被 except 吞掉；重新握手只要 2-5 秒，
    所以每次 RPC 前做一次 alive 检查，断了就重连+重登。
    """

    RECONNECT_COOLDOWN = 20.0
    RANK_CACHE_TTL = 1200.0

    def __init__(self, email: str = "", password: str = "", token: str = ""):
        self.email = email
        self.password = password
        self.access_token = token
        # 只有真正走完 requestConnection + login 才算登录；配置的 token 无法
        # 用于匿名重连（网关仍要求握手），旧版凭 token 直接短路会谎报已登录。
        self._authed = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ch = None
        self._lock = threading.Lock()
        self._next_conn = 0.0
        self._version = ""
        self._cfg = None
        self._cvs = ""
        self._route_id = 0
        self.last_error = ""
        # 登录回包里的自己账号（0 = 还没登过），用于把昵称反查落到自己身上
        self._self_aid = 0
        self._self_nick = ""
        self._live_cache: list = []
        self._live_cache_at = 0.0
        # 段位/PT 缓存：account_id → (时间, fetchAccountInfo 结果)
        self._rank_cache: dict = {}
        # 五个率缓存：account_id → (时间, fetchAccountStatisticInfo 结果)
        self._stat_cache: dict = {}
        # 牌谱屋缓存：昵称 → (时间, {"pid","stats","extended"})；昵称→ID 很贵，缓存久一点
        self._koromo_cache: dict = {}
        self._KOROMO_TTL = 1800.0
        self._contest_cache: list = []
        self._contest_cache_at = 0.0
        # 已留过判场样本的 filter_id（见 _log_unanchored_mode）
        self._fid_logged: set = set()
        # 新场探测区已激活的 filter_id 与上次探测时刻（见 _fetch_live_list）
        self._extra_fids: set = set()
        self._extra_probe_at = 0.0

    # ---- 连接层 ----

    def _ensure_loop(self):
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def ensure_connection(self) -> bool:
        """保证网关连接已建立并完成登录握手。带冷却，避免断开时疯狂重连。"""
        self._ensure_loop()
        with self._lock:
            if self._ch is not None and self._ch.alive and self._authed:
                return True
            now = time.time()
            if now < self._next_conn:
                return False
            self._next_conn = now + self.RECONNECT_COOLDOWN
        try:
            fut = asyncio.run_coroutine_threadsafe(self._reconnect_async(), self._loop)
            return fut.result(75)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"[ms] 重连失败: {self.last_error}")
            return False

    async def _reconnect_async(self) -> bool:
        await self._close_channel()
        await self._connect_async()
        return await self._handshake_async()

    async def _close_channel(self):
        ch, self._ch = self._ch, None
        self._authed = False
        if ch is None:
            return
        try:
            await ch.close()
        except Exception:
            pass

    def _spawn(self, factory, timeout: float = 30.0):
        """在内部循环上执行 factory() 协程；连接断开则重连并重试一次。"""
        if not self.ensure_connection():
            raise ConnectionError(self.last_error or "雀魂网关未连接")
        fut = asyncio.run_coroutine_threadsafe(factory(), self._loop)
        try:
            return fut.result(timeout)
        except (ConnectionError, TimeoutError, OSError) as e:
            logger.warning(f"[ms] RPC 失败({type(e).__name__})，重连后重试: {e}")
            with self._lock:
                self._authed = False
                self._next_conn = 0.0
            if not self.ensure_connection():
                raise
            return asyncio.run_coroutine_threadsafe(factory(), self._loop).result(timeout)

    def login(self) -> bool:
        """同步登录（建立连接 + 握手）。"""
        try:
            self._ensure_loop()
            fut = asyncio.run_coroutine_threadsafe(self._login_async(), self._loop)
            return fut.result(75)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"[ms] 登录失败: {self.last_error}")
            return False

    async def _login_async(self) -> bool:
        if self._ch is None or not self._ch.alive:
            await self._close_channel()
            await self._connect_async()
        return await self._handshake_async()

    async def _connect_async(self):
        async with _session() as s:
            async with s.get(f"{GAME_URL}/1/version.json") as r:
                self._version = (await r.json())["version"]
            async with s.get(f"{GAME_URL}/1/v{self._version}/config.json") as r:
                self._cfg = await r.json()
            async with s.get(f"{GAME_URL}/1/") as r:
                html = await r.text()
            pm = re.search(r"productVersion\s*:\s*[\"']([^\"']+)[\"']", html)
            self._cvs = f"web-{pm.group(1) if pm else self._version.replace('.w', '')}"
            for g in self._cfg["ip"][0]["gateways"]:
                self._route_id = g["id"]
                host = g["url"].replace("https://", "").replace(":8443", "")
                try:
                    ch = MSRPCChannel(f"wss://{host}/gateway")
                    ch._ws = await websockets.connect(
                        ch._endpoint, origin=GAME_URL, additional_headers={"User-Agent": UA},
                        ping_interval=20, open_timeout=10)
                    ch._msg_dispatcher = asyncio.create_task(ch.dispatch_msg())
                    self._ch = ch
                    return
                except Exception as e:
                    logger.debug(f"[ms] 网关 {host} 连接失败: {e}")
                    self._ch = None
                    continue
            raise ConnectionError("无法连接雀魂网关")

    async def _handshake_async(self) -> bool:
        """requestConnection + login。缺 platform="Web" 时网关返回 151。"""
        if not (self.email and self.password):
            self.last_error = "未配置雀魂账号密码"
            return False
        ch = self._ch
        if ch is None or not ch.alive:
            self.last_error = "网关未连接"
            return False
        route = Route(ch)
        lobby = Lobby(ch)
        rreq = pb.ReqRequestConnection()
        rreq.type = 1
        rreq.route_id = self._route_id
        rreq.timestamp = int(time.time())
        # 关键：platform="Web"（proto 字段6），缺失则网关返回151
        await route._channel.send_request(
            ".lq.Route.requestConnection", rreq.SerializeToString() + b"\x32\x03Web")
        req = pb.ReqLogin()
        req.account = self.email
        req.password = hmac.new(b"lailai", self.password.encode(), hashlib.sha256).hexdigest()
        req.reconnect = False
        req.device.platform = "pc"; req.device.hardware = "pc"; req.device.os = "windows"
        req.device.os_version = "win10"; req.device.is_browser = True
        req.device.software = "Chrome"; req.device.sale_platform = "web"
        req.device.screen_width = 1920; req.device.screen_height = 1080
        req.device.user_agent = UA; req.device.screen_type = 1
        req.random_key = str(uuid.uuid1())
        req.client_version.resource = self._version
        req.gen_access_token = True
        req.currency_platforms.append(2)
        req.type = 0
        req.client_version_string = self._cvs
        req.tag = "cn"
        res = await lobby.login(req)
        _check_error(res, "login")
        self.access_token = getattr(res, "access_token", "") or self.access_token
        # 回包里带自己的 account_id：记下来，昵称反查可以优先认自己
        self._self_aid = int(getattr(res, "account_id", 0) or 0) or self._self_aid
        try:
            if res.HasField("account") and res.account.nickname:
                self._self_nick = res.account.nickname
        except Exception:
            pass
        self._authed = True
        self.last_error = ""
        logger.info("[ms] 登录完成")
        return True

    @property
    def authed(self) -> bool:
        return self._authed and self._ch is not None and self._ch.alive

    @property
    def has_credentials(self) -> bool:
        """配置里填了账号密码（能不能登，登了才知道）。"""
        return bool(self.email and self.password)

    @property
    def self_aid(self) -> int:
        """登录回包里的自己的 account_id（0 = 未登录或拿不到）。"""
        return int(self._self_aid or 0)

    @property
    def self_nick(self) -> str:
        """登录回包里的自己的昵称（空串 = 未知）。"""
        return self._self_nick or ""

    def lookup_player(self, account_id=None, nickname=None) -> dict:
        """查询玩家段位/PT（account_id 优先，其次按昵称搜索）。

        已登录：走 WebSocket RPC（含三人数据，最准）。
        未登录/连不上：牌谱屋 API 兜底，仅支持按昵称。
        """
        if not self.ensure_connection():
            if nickname:
                return self._koromo_lookup_nickname(nickname)
            return {}
        if account_id is not None:
            aid = account_id
        elif nickname:
            aid = self._search_aid_by_nickname(nickname)
            if aid is None:
                return {}
        else:
            return {}
        try:
            return self._spawn(lambda: self._fetch_info(aid), 30)
        except Exception as e:
            logger.debug(f"[ms] lookup_player 失败 aid={aid}: {type(e).__name__}: {e}")
            # RPC 失败时回落牌谱屋（仅当给了昵称，能直接按昵称搜）
            if nickname:
                koromo = self._koromo_lookup_nickname(nickname)
                if koromo:
                    return koromo
            return {}

    def seat_bits(self, players, three: bool, field: str = "",
                  peak_season_id: int = 0, peak_category: int = 0) -> list:
        """各家 `段位 pt/上限`（天外有天场再加 `MR 数值`），与 players 下标对位；
        查不到的座位给空串。

        live list 里不带 PT，只能 fetchAccountInfo 一家问一次，所以按账号缓存
        20 分钟——同一个人连着开几场不必反复问。三麻场问的是 level3。
        天外有天是魂天专属的 MR 积分场：`fetchAccountInfo.peak_mr_list` 里取当前
        赛季/类别那条 MR 接在段位后面（`魂天2 8.8 MR 1512`）；账号资料没给就退回
        live 行 `PlayerGameView.peak_mr_list` 自带的那份。
        """
        tianwai = "天外有天" in str(field or "")
        out = []
        for p in players or []:
            aid = p.get("account_id") if isinstance(p, dict) else None
            info = self._rank_of(aid) if aid else {}
            if three:
                # 三麻只认 level3；列表行不带 PT，查不到就留空，不用四麻数据顶替
                bit = ms_level_text(info.get("rank3") or "",
                                    info.get("pt3"), info.get("max_pt3"))
            else:
                bit = ms_level_text(info.get("rank") or "",
                                    info.get("pt"), info.get("max_pt"))
                if not bit:
                    # 查不到人：列表行自带的段位还能报，只是没有分数
                    bit = ms_level_text(p.get("rank") or "", None, None)
            if tianwai:
                mr_hit = ms_pick_mr(info.get("peak_mr"),
                                    category=peak_category or None,
                                    season_id=peak_season_id or None)
                if not mr_hit and isinstance(p, dict):
                    mr_hit = ms_pick_mr(p.get("peak_mr"),
                                        category=peak_category or None,
                                        season_id=peak_season_id or None)
                if mr_hit and mr_hit.get("mr"):
                    bit = f"{bit} MR {mr_hit['mr']}".strip()
            out.append(bit)
        return out

    def _rank_of(self, account_id: int) -> dict:
        now = time.time()
        hit = self._rank_cache.get(account_id)
        if hit and now - hit[0] < self.RANK_CACHE_TTL:
            return hit[1]
        info = self.lookup_player(account_id=account_id) or {}
        if not info:
            return {}          # 查失败别进缓存，下一场还想再试一次
        if len(self._rank_cache) > 512:
            self._rank_cache.clear()
        self._rank_cache[account_id] = (now, info)
        return info

    def seat_rates(self, players, mode) -> list:
        """各家五个率，与 players 下标对位；查不到或这一档没打过给空串。

        mode 就是这一场 GameConfig.mode.mode（1=四東 2=四南 11=三東 12=三南），
        和个人资料界面那四页一一对应。只有段位场有对应的那一页，比赛场/友人房
        传 mode=0，整段不播——拿段位场的数据去说一场友谊赛是另一回事。
        """
        mode = int(mode or 0)
        if mode not in (1, 2, 11, 12):
            return ["" for _ in players or []]
        out = []
        for p in players or []:
            aid = p.get("account_id") if isinstance(p, dict) else None
            out.append(ms_rate_text(self._stat_mode(aid, mode)) if aid else "")
        return out

    def _koromo_for_nick(self, nickname: str, mode: int = 0) -> dict:
        """按昵称取牌谱屋 {"pid","stats","mode_stats"}，带 TTL 缓存。

        先用 search_player 反查 ID，再拉统计接口；任一步失败返回空字典（播报就
        少这一列，不编数）。mode = 当前对局的 GameMode（见 sapk_field_mode），决定
        走 pl3(三麻)/pl4(四麻)、取哪一场的场数/五率/安定，以及缓存键（免得跨场
        串数据）。只有该场牌谱屋没数据时才回退组合统计。
        """
        now = time.time()
        key = f"{nickname}|{mode}"
        hit = self._koromo_cache.get(key)
        if hit and now - hit[0] < self._KOROMO_TTL:
            return hit[1]
        data: dict = {}
        three = mode in SAPK_THREE_MODES
        pl = "pl3" if three else "pl4"
        pid = _koromo_pid(nickname, pl) if nickname else None
        if pid is None and three:
            pid = _koromo_pid(nickname, "pl4")  # 只打三麻但 pl3 没搜到时的兜底
        if pid:
            all_mode = KOROMO_MODE_ALL_3 if three else KOROMO_MODE_ALL
            mode_stats: dict = {}

            def _merged(one_mode: str) -> Optional[dict]:
                """一个 mode 的 stats + extended 合成一摊。

                {}   = 牌谱屋明确没有这个 mode 的数据（可以回退组合统计）；
                None = 请求故障，不知道有没有数据（不能拿组合口径冒充该场，
                       否则场次/安定会把别的场混进来）。"""
                st = _koromo_stats(pid, "player_stats", mode=one_mode, pl=pl)
                if st is None:
                    return None
                if not st:
                    return {}
                ext = _koromo_stats(pid, "player_extended_stats",
                                    mode=one_mode, pl=pl)
                # 顺位均值 avg_rank 在 stats 里，和铳副立在 extended 里，合并成一摊。
                # extended 的 count 是手数（几万），场次必须用 player_stats 的 count。
                # ext 失败（None/{）时只回退到 stats 那半：五率缺的项由雀魂补齐。
                out = dict(st)
                if ext:
                    out.update(ext)
                out["count"] = st.get("count")
                return out

            # 当前场的单一 mode 优先：牌谱屋前端选中一个 mode 才给该场的场数、
            # 五率与安定。组合口径会把各段位场累加（曾把玉场 29 战说成 277 战）。
            merged: Optional[dict] = None
            failed = False
            if mode:
                one = _merged(str(mode))
                if one:
                    mode_stats[str(mode)] = one
                    merged = one
                elif one is None:
                    failed = True          # 单场请求故障，别退回组合统计凑数
            if merged is None and not failed:
                # 该场牌谱屋不收录（银/铜/初心、比赛场）或该场确实没数据才回退组合统计
                merged = _merged(all_mode)
            if merged:
                data = {"pid": pid, "stats": merged, "mode_stats": mode_stats}
        if data:
            if len(self._koromo_cache) > 512:
                self._koromo_cache.clear()
            self._koromo_cache[key] = (now, data)
        return data

    def seat_koromo(self, players, bits: list, rates: list, three: bool,
                    field_mode: int) -> tuple[list, list, list, int]:
        """牌谱屋数据源 → (段位列, 五率行, 名字后缀档位, 雀豪一数量)。

        field_mode = 当前对局的段位场 mode（见 sapk_field_mode）。
        - 段位列 = 原段位 + `|本专场数战`；玉/王座场（含东风版与三麻）再加 `|安定位`。
          场次按该单一场取：牌谱屋前端选中一个 mode 才显示对应场数，组合场数会把
          金/铜/初心各场累加（曾把玉场 29 战说成 277 战）。取不到才回退组合场数。
        - 安定同样按该单一场数据算，且用该场自己的 delta（三麻 RANK_DELTA_3、
          基准 35000），不能用多场组合数据、也不能套别场的常量——否则金/王座的
          高得点会把玉场安定整体抬高，三麻套四人常量会算错。
        - 五率行取牌谱屋扩展统计；牌谱屋缺的项用雀魂五率 rates 补齐。
        - 名字后缀 = 命中档位时 `|标签`（如 `|高手`），播报层拼成 `名字|高手 段位…`。
        - 顺带数段位里"雀豪一"几家，供功能3判断。

        查不到牌谱屋的座位原样保留雀魂 bits/rates，绝不编数。
        """
        players = list(players or [])

        def _one(item):
            nick, bit, rate = item
            try:
                return self._seat_koromo_one(nick, bit, rate, field_mode)
            except Exception as e:
                # 一个座位的数据异常不能带崩整轮播报：这个座位退回雀魂数据即可
                logger.warning(
                    f"[ms] 牌谱屋数据异常，座位回退雀魂数据: {nick} "
                    f"{type(e).__name__}: {e}")
                return bit, rate, ""

        tasks = []
        for i, p in enumerate(players):
            nick = p.get("nickname") if isinstance(p, dict) else None
            bit = bits[i] if i < len(bits) else ""
            rate = rates[i] if i < len(rates) else ""
            tasks.append((nick, bit, rate))
        if len(tasks) > 1:
            # 每家最多三个 HTTP 往返，5 号分片偶发要重试；串行会把轮询线程拖住
            # 几十秒。四家互不依赖，并行查，总耗时≈最慢那一家。
            with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
                results = list(ex.map(_one, tasks))
        else:
            results = [_one(t) for t in tasks]
        out_bits: list = []
        out_rates: list = []
        suffixes: list = []
        haoyi = 0
        for i, (seg, rate_txt, suffix) in enumerate(results):
            bit = tasks[i][1]
            out_bits.append(seg)
            out_rates.append(rate_txt)
            suffixes.append(suffix)
            if "雀豪一" in bit:
                haoyi += 1
        return out_bits, out_rates, suffixes, haoyi

    def _seat_koromo_one(self, nick, bit: str, rate: str,
                         field_mode: int) -> tuple[str, str, str]:
        """单个座位的牌谱屋段位/场次/安定/五率/标签 → (段位列, 五率行, 名字后缀)。"""
        data = self._koromo_for_nick(nick, field_mode) if nick else {}
        if not data:
            return bit, rate, ""
        mode_stats = data.get("mode_stats") or {}
        merged = (mode_stats.get(str(field_mode)) if field_mode else None) \
            or data.get("stats") or {}
        # 场次只取当前场：牌谱屋按场统计，各场累加会把玉场 29 战说成 277 战。
        # 银/铜/初心与比赛场牌谱屋不收录（field_mode=0），不写场次。
        if not field_mode:
            seg = bit
        else:
            n = merged.get("count")
            try:
                count = int(n) if n is not None else 0
            except (TypeError, ValueError):
                count = 0
            seg = f"{bit}|{count}战" if bit else f"{count}战"
        stable_val, stable_txt = None, ""
        if field_mode in SAPK_STABLE_MODES:
            # 魂天玩家在王座场牌谱屋显示「魂天+x.xx」，普通玩家显示安豪/安圣；
            # 数值档位匹配只用普通口径，魂天时没有对应档位就留空。
            stable_val, stable_txt = stable_level_display(merged, field_mode)
        if stable_txt:
            seg += f"|{stable_txt}"
        tier = match_tier(stable_val, _TIERS) if _TIER_LABELS else ""
        # 牌谱屋优先、缺项用雀魂补齐：extended 端点挂了也不至于只剩一个"顺"
        rate_txt = merge_koromo_rates(_koromo_extended_rate(merged), rate)
        return seg, rate_txt, (f"|{tier}" if tier else "")

    def _stat_mode(self, account_id: int, mode: int) -> dict:
        """段位场统计里 mode 那一档；回包按账号缓存 20 分钟（和段位分同一口径）。"""
        now = time.time()
        hit = self._stat_cache.get(account_id)
        if hit and now - hit[0] < self.RANK_CACHE_TTL:
            resp = hit[1]
        else:
            try:
                resp = self.stat_raw(account_id) or {}
            except Exception as e:
                logger.debug(f"[ms] 统计取不到 {account_id}: {type(e).__name__}: {e}")
                return {}
            if not resp:
                return {}      # 查失败别进缓存，下一场还想再试一次
            if len(self._stat_cache) > 512:
                self._stat_cache.clear()
            self._stat_cache[account_id] = (now, resp)
        blk = ((resp.get("detail_data") or {}).get("rank_statistic") or {})
        blk = ((blk.get("total_statistic") or {}).get("all_level_statistic") or {})
        for gm in blk.get("game_mode") or []:
            if int(gm.get("mode") or 0) == mode:
                return gm
        return {}

    def _koromo_lookup_nickname(self, nickname: str) -> dict:
        """牌谱屋按昵称反查：search_player/<昵称> 一步返回 id+level（段位+分数）。

        四人(pl4)与三人(pl3)是两条记录，都查、命中后合并；精确匹配昵称。
        未找到或网络异常返回 {}。

        注意：牌谱屋 search_player 返回不带服务器字段，单条精确匹配时视为
        国服；若同一昵称命中多条（重名/跨服），调用方应走 _koromo_search_candidates
        列出候选由用户选择，不要盲目取第一条。
        """
        d: dict = {}
        for suffix, three in (("pl4", False), ("pl3", True)):
            try:
                items = _koromo_search_player(suffix, nickname)
                for item in items or []:
                    if item.get("nickname") != nickname or not item.get("id"):
                        continue
                    if not d:
                        d = {"account_id": int(item["id"]),
                             "nickname": item.get("nickname") or "?"}
                    lvl = item.get("level") or {}
                    level_id = lvl.get("id") or 0
                    if three:
                        d["rank3"] = ms_rank_name(level_id)
                        d["pt3"] = lvl.get("score", 0)
                        d["max_pt3"] = ms_level_up(level_id)
                        d["level3"] = level_id
                    else:
                        d["rank"] = ms_rank_name(level_id)
                        d["pt"] = lvl.get("score", 0)
                        d["max_pt"] = ms_level_up(level_id)
                        d["level"] = level_id
            except Exception:
                continue
        return d

    def koromo_search_candidates(self, nickname: str) -> list:
        """公开：按昵称搜索候选（免登录，牌谱屋）。供 mspt/msadd 在重名时列出选择。"""
        return self._koromo_search_candidates(nickname)

    def _koromo_search_candidates(self, nickname: str) -> list:
        """按昵称搜索候选玩家（牌谱屋，免登录），用于重名/多服时的选择。

        只返回精确匹配昵称的记录，每条含 account_id、昵称、四人/三人段位与 PT。
        牌谱屋不返回服务器字段，因此无法直接判定国服，需由调用方决定；
        单条候选时可直接使用，多条时列出给用户挑。
        网络异常或无匹配返回 []。
        """
        seen = {}
        for suffix, three in (("pl4", False), ("pl3", True)):
            try:
                items = _koromo_search_player(suffix, nickname)
                for item in items or []:
                    if item.get("nickname") != nickname or not item.get("id"):
                        continue
                    aid = int(item["id"])
                    entry = seen.get(aid)
                    if entry is None:
                        entry = {"account_id": aid,
                                 "nickname": item.get("nickname") or nickname,
                                 "rank": "?", "pt": 0, "max_pt": 0,
                                 "rank3": None, "pt3": 0, "max_pt3": 0}
                        seen[aid] = entry
                    lvl = item.get("level") or {}
                    level_id = lvl.get("id") or 0
                    if three:
                        entry["rank3"] = ms_rank_name(level_id)
                        entry["pt3"] = lvl.get("score", 0)
                        entry["max_pt3"] = ms_level_up(level_id)
                    else:
                        entry["rank"] = ms_rank_name(level_id)
                        entry["pt"] = lvl.get("score", 0)
                        entry["max_pt"] = ms_level_up(level_id)
            except Exception:
                continue
        return list(seen.values())

    def _search_aid_by_nickname(self, nickname: str) -> Optional[int]:
        """按昵称搜索 account_id。

        顺序：自己（登录回包）→ 官方 searchAccountByPattern → 牌谱屋 → 实时观战列表。
        返回精确匹配的 account_id；找不到返回 None。

        牌谱屋从 2026-11 起要 captcha token（429 x-cap-token-required），基本必空，
        所以把官方 RPC 提到前面：配了账号就走登录态，不再指望第三方站点。
        """
        try:
            return self._spawn(
                lambda: self._search_by_nickname_async(nickname), 30)
        except Exception:
            return None

    async def _search_by_nickname_async(self, nickname: str) -> Optional[int]:
        nickname = (nickname or "").strip()
        if not nickname:
            return None
        # 1) 自己：login 回包已经给了 account_id（多半还带昵称），对上就直接用
        if self._self_aid:
            if nickname == self._self_nick:
                return self._self_aid
            try:
                own = await self._fetch_info(self._self_aid)
                if (own or {}).get("nickname") == nickname:
                    return self._self_aid
            except Exception:
                pass
        # 2) 官方 searchAccountByPattern（需登录态；国服多数不实现，报错就往下走）
        try:
            lobby = Lobby(self._ch)
            req = pb.ReqSearchAccountByPattern()
            req.pattern = nickname
            res = await lobby.search_account_by_pattern(req)
            code = res.error.code if (res.error and res.error.code) else 0
            if code:
                _warn_search_once(f"searchAccountByPattern 返回 error.code={code}")
            else:
                for aid in res.match_accounts:
                    try:
                        info = await self._fetch_info(aid)
                    except Exception:
                        continue
                    if info.get("nickname") == nickname:
                        return aid
        except Exception as e:
            _warn_search_once(f"{type(e).__name__}: {e}")
        # 3) 牌谱屋（amae-koromo）免登录兜底：现在多半被 captcha 拦成空
        for suffix in ("pl4", "pl3"):
            try:
                items = await asyncio.to_thread(_koromo_search_player, suffix, nickname)
                for item in items or []:
                    if item.get("nickname") == nickname and item.get("id"):
                        return int(item["id"])
            except Exception:
                continue
        # 4) 实时观战列表精确匹配（只覆盖正在对局的人）
        try:
            live = await self._fetch_live_list()
            for game in live:
                for p in game.get("players", []):
                    if p.get("nickname") == nickname and p.get("account_id"):
                        return p["account_id"]
        except Exception:
            pass
        return None

    async def _fetch_info(self, aid: int) -> dict:
        lobby = Lobby(self._ch)
        ri = pb.ReqAccountInfo(); ri.account_id = aid
        ai = await lobby.fetch_account_info(ri)
        _check_error(ai, "fetchAccountInfo")
        acc = ai.account
        lvl = acc.level
        lvl3 = acc.level3 if acc.HasField("level3") else None
        d = {
            "account_id": aid,
            "nickname": acc.nickname,
            "rank": ms_rank_name(lvl.id),
            "pt": lvl.score,
            "max_pt": ms_level_up(lvl.id),
            "level": lvl.id,
            "level3": lvl3.id if lvl3 else 0,
            # 天外有天 MR（魂天专属段位场）：每个赛季/模式各一条，非魂天为空
            "peak_mr": ms_peak_mr_entries(acc.peak_mr_list),
        }
        if lvl3 is not None and lvl3.id:
            d["rank3"] = ms_rank_name(lvl3.id)
            d["pt3"] = lvl3.score
            d["max_pt3"] = ms_level_up(lvl3.id)
        return d

    def stat_raw(self, account_id: int) -> dict:
        """fetchAccountStatisticInfo 的原样回包 → dict，供 _stat_mode 取那一档计数器。"""
        return self._spawn(lambda: self._fetch_stat(account_id), 30)

    async def _fetch_stat(self, aid: int) -> dict:
        from google.protobuf.json_format import MessageToDict
        lobby = Lobby(self._ch)
        ri = pb.ReqAccountStatisticInfo(); ri.account_id = aid
        res = await lobby.fetch_account_statistic_info(ri)
        _check_error(res, "fetchAccountStatisticInfo")
        return MessageToDict(res, preserving_proto_field_name=True)

    # ---- 实时观战（live）接口 ----

    def get_live_list(self, max_age: float = 0.0) -> list:
        """当前进行中的对局列表。

        max_age>0 时使用缓存：全量 sweep 要发 30 个请求，轮询线程没必要
        每 30 秒重跑一次；开局检测只需要 uuid→玩家/场 的映射稍微滞后无妨。
        """
        if max_age > 0:
            with self._lock:
                if self._live_cache and time.time() - self._live_cache_at < max_age:
                    return self._live_cache
        live = self._spawn(self._fetch_live_list, 60)
        with self._lock:
            self._live_cache = live
            self._live_cache_at = time.time()
        return live

    async def _fetch_live_list(self) -> list:
        # 遍历所有有效模式（LIVE_MODE_IDS）拉取，按 uuid 去重合并为全量可观战对局。
        # 单个模式请求失败（如 code 8 或网络抖动）不影响其他模式，仍返回已拉到的部分；
        # 调用方可在结果为空时再用 fetchAccountState 兜底检测 playing 状态。
        # 新场探测区（含「天外有天」可能的新 filter_id）低频轮询，发现非空即激活常驻。
        now = time.time()
        probing = now - self._extra_probe_at >= EXTRA_PROBE_INTERVAL
        if probing:
            self._extra_probe_at = now
        fids = list(LIVE_MODE_IDS) + sorted(self._extra_fids)
        if probing:
            fids += [f for f in EXTRA_LIVE_MODE_IDS if f not in self._extra_fids]
        seen = set()
        out = []
        # 分批并发（每批 6 个），避免一次性发起过多请求触发服务器限流。
        for i in range(0, len(fids), 6):
            chunk = fids[i:i + 6]
            results = await asyncio.gather(
                *(self._fetch_live_list_mode(fid) for fid in chunk),
                return_exceptions=True)
            for r in results:
                if isinstance(r, Exception) or not r:
                    continue
                for game in r:
                    fid = int(game.get("filter_id") or 0)
                    if fid in EXTRA_LIVE_MODE_IDS:
                        self._extra_fids.add(fid)
                    if game["uuid"] in seen:
                        continue
                    seen.add(game["uuid"])
                    out.append(game)
        return out

    async def _fetch_live_list_mode(self, filter_id: int) -> list:
        """拉取单个模式 filter_id 下的进行中对局列表。

        无效模式或服务器返回错误（如 code 8）时返回空列表，不抛异常。
        """
        lobby = Lobby(self._ch)
        req = pb.ReqGameLiveList(); req.filter_id = filter_id
        res = await lobby.fetch_game_live_list(req)
        if res.HasField("error") and res.error.code != 0:
            return []
        self._log_unanchored_mode(filter_id, res.live_list)
        return [self._live_row(lv, filter_id=filter_id) for lv in res.live_list]

    def _log_unanchored_mode(self, filter_id: int, live_list) -> None:
        """还没锚定场名的 filter_id，第一次拿到对局时留一行样本，好补 MS_LIVE_FID_FIELD。

        每个 filter_id 只记一次：判场靠的是"请求哪个 fid 得到哪批局"，样本不用一直刷。
        """
        if not live_list or filter_id in MS_LIVE_FID_FIELD or filter_id in TIANWAI_FIDS:
            return
        if filter_id in self._fid_logged:
            return
        self._fid_logged.add(filter_id)
        cfg = live_list[0].game_config
        tiers = [p.level.id // 100 % 100 for p in live_list[0].players]
        field = ms_field_name(tiers, cfg.meta.mode_id, filter_id)
        logger.info(f"[ms] live fid={filter_id} 未锚定：mode_id={cfg.meta.mode_id} "
                    f"mode={cfg.mode.mode} 行数={len(live_list)} 首家段位={tiers} "
                    f"判场={field}（确认后可把 fid/mode_id 加入锚定表）")

    @staticmethod
    def _live_row(lv, contest: str = "", filter_id: int = 0) -> dict:
        """GameLiveHead → 跟踪列表用的一行。

        contest 非空时是比赛场：场名直接用比赛名（段位推断对比赛没意义）。
        filter_id 是拉这一行时用的场参数，判场比段位推断可靠。
        段位按这一局的规则取：四人赛用 level，三人赛用 level3；比赛场既可能
        是四麻也可能是三麻，不能因为是比赛场就一律取 level3。
        """
        cfg = lv.game_config
        mode = cfg.mode.mode if cfg.HasField("mode") else 0
        three = ms_game_is_three(mode, len(lv.players))
        meta = cfg.meta
        # GameMetaData.peak_mr_list（PeakMrItem）是这一场开局时同桌各家的 MR，
        # 按 account_id 建索引，给 PlayerGameView 没填 peak_mr_list 时兜底。
        mr_by_aid = {}
        try:
            for m in meta.peak_mr_list:
                try:
                    aid_m, mr_v = int(m.account_id or 0), int(m.mr or 0)
                except (TypeError, ValueError):
                    continue
                if aid_m and mr_v:
                    mr_by_aid[aid_m] = mr_v
        except AttributeError:
            pass
        players = []
        tiers = []
        for idx, p in enumerate(lv.players):
            lvl_id = p.level3.id if three and p.HasField("level3") else 0
            if not lvl_id:
                lvl_id = p.level.id if p.HasField("level") else 0
            tiers.append(lvl_id // 100 % 100)
            aid = int(p.account_id or 0)
            peak_mr = ms_peak_mr_entries(p.peak_mr_list)
            if not peak_mr and aid in mr_by_aid:
                peak_mr = [{"category": int(meta.peak_category or 0),
                            "season_id": int(meta.peak_season_id or 0),
                            "mr": ms_mr_value(mr_by_aid[aid]),
                            "rank": 0, "game_count": 0}]
            players.append({
                "seat": idx,
                "account_id": aid,
                "nickname": p.nickname or "",
                "level": lvl_id,
                "rank": ms_rank_name(lvl_id),
                "peak_mr": peak_mr,
            })
        row = {
            "uuid": lv.uuid,
            "start_time": lv.start_time,
            "category": cfg.category,
            "three": three,
            # GameConfig.mode.mode：1/2/11/12，和 fetchAccountStatisticInfo 里
            # AccountStatisticByGameMode.mode 同一套编号，五个率按它取对应那一档
            "mode": mode,
            "mode_id": meta.mode_id,
            "filter_id": filter_id,
            # 天外有天场：当前 MR 赛季与类别（0 = 非 MR 场）
            "peak_season_id": int(meta.peak_season_id or 0),
            "peak_category": int(meta.peak_category or 0),
            "field": contest or ms_room_name(cfg, tiers, filter_id),
            "players": players,
            "live": True,
        }
        if contest:
            row["contest"] = contest
        return row

    # ---- 比赛场（自定义赛事）----

    def get_contest_rows(self, record_limit: int = 3, contest_id: int = 0,
                         unique_id: str = "") -> list:
        """比赛场的对局行：进行中的 + 每场最近终局的（后者只能走牌谱回放）。

        默认只看账号参加的比赛；contest_id / unique_id 可以指到别的比赛。
        行形状与 get_live_list 一致，多带 contest / live 两个键。
        """
        return self._spawn(
            lambda: self._fetch_contest_rows(record_limit, contest_id, unique_id), 90)

    async def _fetch_contest_rows(self, record_limit: int,
                                  contest_id: int = 0, unique_id: str = "") -> list:
        lobby = Lobby(self._ch)
        items = []
        if contest_id:
            res = await lobby.fetch_customized_contest_by_contest_id(
                pb.ReqFetchCustomizedContestByContestId(contest_id=int(contest_id)))
            _check_error(res, "fetchCustomizedContestByContestId")
            if res.HasField("contest_info"):
                ci = res.contest_info
                items = [(ci.unique_id, ci.contest_name, ci.contest_id)]
        else:
            res = await lobby.fetch_customized_contest_list(pb.ReqFetchCustomizedContestList())
            _check_error(res, "fetchCustomizedContestList")
            items = [(ct.unique_id, ct.contest_name, ct.contest_id) for ct in res.contests]
            if unique_id:
                items = [it for it in items if str(it[0]) == str(unique_id)]
                if not items:
                    items = [(int(unique_id), "", 0)]
        out = []
        for uid, raw_name, cid in items:
            full = (raw_name or "").strip() or f"比赛{uid}"
            name = ms_contest_label(full)
            try:
                lr = await lobby.fetch_customized_contest_game_live_list(
                    pb.ReqFetchCustomizedContestGameLiveList(unique_id=int(uid)))
            except Exception as e:
                logger.debug(f"[ms] 比赛直播列表失败 uid={uid}: {e}")
                lr = None
            if lr is not None and not (lr.HasField("error") and lr.error.code):
                for lv in lr.live_list:
                    row = self._live_row(lv, contest=name)
                    row["contest_full"] = full
                    row["contest_id"] = cid
                    out.append(row)
            try:
                rr = await lobby.fetch_customized_contest_game_records(
                    pb.ReqFetchCustomizedContestGameRecords(unique_id=int(uid)))
            except Exception as e:
                logger.debug(f"[ms] 比赛牌谱索引失败 uid={uid}: {e}")
                continue
            if rr.HasField("error") and rr.error.code:
                continue
            for rg in list(rr.record_list)[:record_limit]:
                row = ms_record_row(rg, contest=name)
                row["live"] = False
                row["contest_full"] = full
                row["contest_id"] = cid
                out.append(row)
        return out

    def get_account_states(self, account_ids: list) -> dict:
        """查询一批账号的在线/对局状态（fetchAccountState，无需观战权限）。

        返回 {account_id: {"is_online": bool, "playing_uuid": str|None,
                           "category": int, "meta": dict|None}}
        网络异常或无结果返回 {}。
        """
        if not account_ids:
            return {}
        try:
            return self._spawn(lambda: self._fetch_account_states(account_ids), 30)
        except Exception as e:
            logger.warning(f"[ms] 状态查询失败: {e}")
            return {}

    async def _fetch_account_states(self, account_ids: list) -> dict:
        lobby = Lobby(self._ch)
        req = pb.ReqAccountList()
        req.account_id_list.extend(account_ids)
        res = await lobby.fetch_account_state(req)
        out = {}
        if res.HasField("error") and res.error.code != 0:
            return out
        for st in res.states:
            playing_uuid = None
            category = 0
            meta = None
            if st.HasField("playing"):
                playing_uuid = st.playing.game_uuid or None
                category = st.playing.category or 0
                if st.playing.HasField("meta"):
                    meta = {
                        "room_id": st.playing.meta.room_id,
                        "mode_id": st.playing.meta.mode_id,
                    }
            out[st.account_id] = {
                "is_online": st.is_online,
                "playing_uuid": playing_uuid,
                "category": category,
                "meta": meta,
            }
        return out

    def get_game_record(self, uuid_str: str) -> dict:
        """拉取已结束对局的完整牌谱（GameDetailRecords.actions）。
        返回 {"head": {...}, "actions": [GameAction...]}"""
        return self._spawn(lambda: self._fetch_game_record(uuid_str), 30)

    async def _fetch_game_record(self, uuid_str: str) -> dict:
        lobby = Lobby(self._ch)
        req = pb.ReqGameRecord()
        req.game_uuid = uuid_str
        req.client_version_string = self._cvs
        res = await lobby.fetch_game_record(req)
        _check_error(res, "fetchGameRecord")
        head_info = {}
        if res.HasField("head"):
            h = res.head
            acc_by_seat = {}
            for a in h.accounts:
                acc_by_seat[a.seat] = a
            point_by_seat = {}
            pt_by_seat = {}
            mr_by_seat = {}
            if h.HasField("result"):
                for p in h.result.players:
                    point_by_seat[p.seat] = ms_final_point(p)
                    pt_by_seat[p.seat] = float(p.grading_score)
                    # 天外有天场才有值（origin_mr/final_mr 是开局与终局的 MR 积分）
                    mr_by_seat[p.seat] = (int(getattr(p, "origin_mr", 0) or 0),
                                          int(getattr(p, "final_mr", 0) or 0))
            players = []
            tiers = []
            for seat in range(4):
                a = acc_by_seat.get(seat)
                if a is None:
                    continue
                tiers.append(a.level.id // 100 % 100)
                om, fm = mr_by_seat.get(seat, (0, 0))
                players.append({
                    "seat": seat,
                    "account_id": a.account_id or 0,
                    "nickname": a.nickname or "",
                    "level": a.level.id,
                    "rank": ms_rank_name(a.level.id),
                    # 服务端给的终局绝对点数（不是相对原点的净胜点）
                    "final_point": point_by_seat.get(seat, 0),
                    "grading_score": pt_by_seat.get(seat, 0.0),
                    "origin_mr": om,
                    "final_mr": fm,
                })
            head_info = {
                "uuid": h.uuid,
                "start_time": h.start_time,
                "end_time": h.end_time,
                "category": h.config.category,
                "peak_season_id": int(h.config.meta.peak_season_id or 0),
                "peak_category": int(h.config.meta.peak_category or 0),
                "field": ms_room_name(h.config, tiers),
                "players": players,
            }
        # res.data 是 Any 包装的 GameDetailRecords
        actions = []
        type_name, gd = decode_action_data(res.data)
        if type_name == "GameDetailRecords":
            for a in gd.actions:
                actions.append({"type": a.type, "result": a.result})
        return {"head": head_info, "actions": actions}

    def get_game_detail(self, uuid_str: str) -> dict:
        """完整牌谱 + 选手信息，交给 ms_live 逐局解析。

        未结束时服务器回 1203（牌谱只在终局后生成），这里原样抛 MSRpcError，
        由调用方继续轮询，不做任何"猜"的兜底。
        """
        return self._spawn(lambda: self._fetch_game_detail(uuid_str), 30)

    async def _fetch_game_detail(self, uuid_str: str) -> dict:
        lobby = Lobby(self._ch)
        req = pb.ReqGameRecord()
        req.game_uuid = uuid_str
        req.client_version_string = self._cvs
        res = await lobby.fetch_game_record(req)
        _check_error(res, "fetchGameRecord")
        out = {"uuid": uuid_str, "head_obj": None, "detail": None,
               "names": [], "field": "", "result": []}
        if res.HasField("head"):
            h = res.head
            out["head_obj"] = h
            acc = {a.seat: a for a in h.accounts}
            tiers = [acc[s].level.id // 100 % 100 for s in range(4) if s in acc]
            out["names"] = [acc[s].nickname if s in acc else "" for s in range(4)]
            out["field"] = ms_room_name(h.config, tiers)
            if h.HasField("result"):
                # [(座位, 终局绝对点数, 段位分变化, 开局MR, 终局MR)]
                # grading_score 是段位分变化——比赛场那几场服务端填的是 0；
                # origin_mr/final_mr 只有天外有天场才填，其余场是 0。
                out["result"] = [(int(p.seat), ms_final_point(p),
                                  float(p.grading_score),
                                  int(getattr(p, "origin_mr", 0) or 0),
                                  int(getattr(p, "final_mr", 0) or 0))
                                 for p in h.result.players]
            out["peak_season_id"] = int(h.config.meta.peak_season_id or 0)
            out["peak_category"] = int(h.config.meta.peak_category or 0)
            out["start_time"] = h.start_time
            out["end_time"] = h.end_time
        tn, det = decode_action_data(res.data)
        if tn == "GameDetailRecords":
            out["detail"] = det
        return out

    def get_observe_auth(self, uuid_str: str) -> dict:
        """申请观战票：{token, location, delay}。

        用的是网页客户端实测在调的 Lobby.fetchOBToken(uuid)；`createGameObserveAuth`
        对本账号一律 1216，而且抓包看客户端根本不经过它，别再往那边敲。
        location 就是观战节点的 wss 地址（与登录网关同主机的 /ob，实测通用）。
        """
        return self._spawn(lambda: self._fetch_observe_auth(uuid_str), 20)

    async def _fetch_observe_auth(self, uuid_str: str) -> dict:
        lobby = Lobby(self._ch)
        res = await lobby.fetch_ob_token(pb.ReqFetchOBToken(uuid=uuid_str))
        _check_error(res, "fetchOBToken")
        return {"token": res.token, "location": self.observe_endpoint(),
                "delay": res.delay, "create_time": res.create_time,
                "start_time": res.start_time}

    def observe_endpoint(self) -> str:
        """观战节点 = 登录网关同主机的 /ob（实测 route-2/4/5/6 都收同一张票）。"""
        host = ""
        m = re.match(r"wss?://([^/]+)", (self._ch._endpoint if self._ch else "") or "")
        if m:
            host = m.group(1)
        return f"wss://{host or 'route-2.maj-soul.com'}/ob"


# 简易 HTTP 会话（复用代理配置）


def _session():
    """HTTP 会话：TLS 走完整证书校验（旧版这里是 ssl=False，等于不验证书）。"""
    import aiohttp
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_ssl_ctx()))


class MahjongSoulWatcher:
    """雀魂开局/结束检测（后台轮询线程）。

    检测源用 fetchGameLiveList：每个 filter_id 返回该场进行中的对局（含各家
    account_id 和昵称），按订阅账号命中即可开局，无需好友关系、无需观战票。
    fetchAccountState 的 playing 字段实测在 CN 服从不下发（订阅号、插件自己的号、
    直播列表现捞的对局三种都验过），只能当补充源，不能依赖。
    """

    # 对局离开 live list 后容忍的轮数；单次拉取抖动不该被当成散场
    END_GRACE = 2
    # live list 每个模式只有 100 行（实测玉之间最旧只见 4 分多钟），掉出列表 ≠ 散场，
    # 所以散场以"牌谱可读"为准。牌谱那条路整个坏掉时，才退回到离场计时。
    END_UNCONFIRMED = 45 * 60
    # 一场对局最长留档，超过就丢弃（掉线/异常时的兜底）
    GAME_TTL = 6 * 3600
    # 牌谱接口连续报真错误多少次才退避。不再永久关死：暂停一段后自动重试，
    # 避免一阵抖动/临时限流把整条终局牌谱路废掉，之后再也没有名次和点数。
    RECORD_FAIL_LIMIT = 3
    RECORD_BACKOFF_BASE = 60       # 首次退避 60 秒
    RECORD_BACKOFF_MAX = 10 * 60   # 退避封顶 10 分钟
    # 这两个 code 是时机问题不是权限问题，等着就好：
    #   1203 = 终局后牌谱还没生成；540 = 对局还在进行中（实测掉出 live list
    #   的进行中局一律回 540，旧版把它当接口坏掉，3 次就把牌谱这条路整个关了，
    #   于是散场退化成 45 分钟计时、终局点数也丢了）
    RECORD_WAIT_CODES = (1203, 540)

    def __init__(self, client, notifier, poll_interval: int = 30,
                 on_new_game=None, contest_ids=None):
        self.client = client
        # notifier(text, account_ids, field)：由 main 决定推给哪些会话
        self._notifier = notifier
        # 发现新的订阅对局时把这场交给主程序（和天凤同一条路：主程序去挂观战流收终局）
        self.on_new_game = on_new_game
        # 返回"要额外侦测的比赛号"（本群登记的比赛场）。段位场靠 live list，
        # 比赛场得按 contest_id 单独查，所以每轮多这一份。
        self._contest_ids = contest_ids or (lambda: [])
        self._interval = max(15, int(poll_interval))
        self.watching: dict[int, str] = {}   # account_id → 昵称
        self._games: dict[str, dict] = {}    # uuid → 对局状态
        self._thread = None
        self._stop = threading.Event()
        # 牌谱路启用标志（保留给 wgstat 展示用）。真报错不再永久关死，改为退避：
        # 连续 RECORD_FAIL_LIMIT 次真错误后暂停重试，退避翻倍到上限，成功即清零。
        self.record_detail = True
        self._record_fails = 0
        self._record_pause_until = 0.0   # 退避到这个时间点前不再请求牌谱
        self._record_backoff = self.RECORD_BACKOFF_BASE
        self._record_last_error = ""

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def add(self, account_id, nickname: str = "") -> None:
        self.watching[int(account_id)] = nickname or str(account_id)

    def remove(self, account_id) -> bool:
        return self.watching.pop(int(account_id), None) is not None

    def clear(self) -> None:
        self.watching.clear()
        self._games.clear()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> list:
        """当前跟踪中的对局，供 wgstat 展示。"""
        out = []
        for g in self._games.values():
            names = " ".join(
                p.get("nickname", "?") for p in g["players"] if p.get("nickname"))
            if not names:
                names = " ".join(self.watching.get(a, str(a)) for a in sorted(g["accounts"]))
            out.append({
                "mid": ms_short_id(g["uuid"]),
                "uuid": g["uuid"],
                "field": g["field"],
                "players": names,
                "since": time.strftime("%H:%M", time.localtime(g["start_ts"])),
                "accounts": sorted(g["accounts"]),
            })
        return out

    def tracked_game(self, code: str) -> Optional[dict]:
        """按四位码取正在跟踪的那场，返回 wg/观战会话能直接用的对局行。

        live list 只有 100 行，开局四分钟后就查不到了；这种场 wg <四位码> 还想
        逐局播，就得从这里的在局表拿完整 uuid。
        """
        code = (code or "").lower()
        for g in self._games.values():
            if ms_short_id(g["uuid"]).lower() != code:
                continue
            return {
                "uuid": g["uuid"],
                "field": g["field"],
                "mode": g.get("mode") or 0,
                "players": list(g["players"]),
                "start_time": g["start_ts"],
                "live": True,
            }
        return None

    def forget(self, uuid_str: str) -> bool:
        """主程序那条自动观战流已把终局播掉了：这场不用再等牌谱。"""
        return self._games.pop(str(uuid_str or ""), None) is not None

    def _announce_new(self, game: dict, members: list) -> None:
        """刚发现的一场交给 on_new_game；给的是快照，之后轮询线程怎么改都不影响它。"""
        if not self.on_new_game:
            return
        try:
            self.on_new_game({
                "uuid": game["uuid"],
                "field": game.get("field") or "",
                "mode": game.get("mode") or 0,
                "players": list(game.get("players") or []),
                "accounts": set(members or ()),
                "start_time": game.get("start_ts"),
                "live": True,
            })
        except Exception as e:
            logger.debug(f"[ms] on_new_game 失败: {e}")

    # ---- 轮询 ----

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as e:
                logger.warning(f"[ms] 轮询异常: {type(e).__name__}: {e}")
            self._stop.wait(self._interval)

    def _poll_once(self) -> None:
        if not self.watching:
            return
        if not self.client.authed and not self.client.login():
            logger.info(f"[ms] 未登录，跳过本轮: {self.client.last_error}")
            return
        live = self._live_by_uuid()
        for cid in self._contest_ids_safe():
            try:
                rows = self.client.get_contest_rows(2, contest_id=cid) or []
            except Exception as e:
                logger.debug(f"[ms] 比赛 {cid} 直播列表失败: {e}")
                continue
            for row in rows:
                # 只认进行中的：record_limit 那几行是终局牌谱索引，不能当开局
                if row.get("live", True) and row.get("uuid"):
                    live.setdefault(row["uuid"], row)
        playing: dict[str, list[int]] = {}
        for uuid_str, row in live.items():
            members = sorted({int(p["account_id"]) for p in row.get("players", [])
                              if int(p.get("account_id") or 0) in self.watching})
            if members:
                playing[uuid_str] = members
        try:
            states = self.client.get_account_states(list(self.watching))
        except Exception as e:
            logger.debug(f"[ms] fetchAccountState 失败（不影响 live list 主源）: {e}")
            states = {}
        for aid, st in states.items():
            uuid_str = st.get("playing_uuid")
            if uuid_str:
                playing.setdefault(uuid_str, []).append(int(aid))

        now = time.time()
        for uuid_str, members in playing.items():
            game = self._games.get(uuid_str)
            if game is None:
                game = self._open_game(uuid_str, members, live.get(uuid_str))
                self._games[uuid_str] = game
                # 一发现就交给主程序挂观战流：终局靠流里的终局帧，不等牌谱
                self._announce_new(game, members)
            game["accounts"].update(members)
            game["last_seen"] = now
            game["gone"] = 0
            if not game["pushed"]:
                game["pushed"] = True
                self._push_start(game)

        for uuid_str, game in list(self._games.items()):
            if uuid_str in playing:
                continue
            game["gone"] += 1
            if game["gone"] < self.END_GRACE:
                continue
            if self.record_detail:
                # 掉出 100 行窗口和真散场在 live list 里一模一样，只有牌谱能分开两者
                head = self._try_record(uuid_str)
                if head is not None:
                    self._games.pop(uuid_str, None)
                    if game["pushed"]:
                        self._push_end(game, head)
                    continue
                # 牌谱还没生成（1203/540）或正处退避窗口：等够 END_UNCONFIRMED
                # 还没读出来就按离场计时收场，别让对局一直挂在表里吞终局播报。
                if now - game["last_seen"] > self.END_UNCONFIRMED:
                    self._games.pop(uuid_str, None)
                    if game["pushed"]:
                        self._push_end(game, None)
            elif now - game["last_seen"] > self.END_UNCONFIRMED:
                self._games.pop(uuid_str, None)
                if game["pushed"]:
                    self._push_end(game, None)

        for uuid_str, game in list(self._games.items()):
            if now - game["start_ts"] > self.GAME_TTL:
                logger.info(f"[ms] 对局 {uuid_str} 超时留档，丢弃")
                self._games.pop(uuid_str, None)

    def _live_by_uuid(self) -> dict:
        """live list 索引（uuid → 对局行）；拉不到就返回空表，本轮没有开局可检测。"""
        try:
            return {g["uuid"]: g for g in self.client.get_live_list(max_age=45)}
        except Exception as e:
            logger.debug(f"[ms] live list 拉取失败: {e}")
            return {}

    def _contest_ids_safe(self) -> list:
        """登记的比赛号；回调出错就当没有，别让一轮轮询整个挂掉。"""
        try:
            return list(self._contest_ids() or [])
        except Exception as e:
            logger.debug(f"[ms] 取登记比赛号失败: {e}")
            return []

    def _open_game(self, uuid_str: str, members: list[int], lg: Optional[dict]) -> dict:
        players = list((lg or {}).get("players", []))
        field = (lg or {}).get("field") or "未知场"
        # live / 牌谱行已按 GameConfig.mode.mode 定好三麻四麻；比赛名以「三」
        # 开头时按场名猜会错判成三麻，别再用场名兜底。
        three = (lg or {}).get("three")
        if three is None:
            three = len(players) == 3
        start_pt = {}
        for aid in members:
            try:
                info = self.client.lookup_player(account_id=aid)
            except Exception as e:
                logger.debug(f"[ms] 段位分基线取不到 {aid}: {e}")
                info = {}
            if info:
                start_pt[aid] = info
        return {
            "uuid": uuid_str,
            "field": field,
            "mode": (lg or {}).get("mode") or 0,
            # 天外有天场：当前 MR 赛季/类别，座位列取 MR 时用来对齐那一条
            "peak_season_id": (lg or {}).get("peak_season_id") or 0,
            "peak_category": (lg or {}).get("peak_category") or 0,
            "players": players,
            "three": three,
            "accounts": set(members),
            # 开局时刻取 live list 的真实 start_time：发现可能比开局晚半分钟，
            # 用它算"用时"和列表里的开始时间才对得上。
            "start_ts": (lg or {}).get("start_time") or time.time(),
            "last_seen": time.time(),
            "gone": 0,
            "pushed": False,
            "start_pt": start_pt,
        }

    # ---- 推送 ----

    def _seats(self, game: dict) -> tuple[list, list]:
        """(这一场里被订阅的昵称, 同桌各家昵称)。"""
        players = game["players"]
        names = [p.get("nickname") or "?" for p in players]
        if not names:
            names = [self.watching.get(a, str(a)) for a in sorted(game["accounts"])]
        hits = [p.get("nickname") for p in players
                if p.get("account_id") in game["accounts"] and p.get("nickname")]
        if not hits:
            hits = [self.watching.get(a) for a in sorted(game["accounts"])
                    if self.watching.get(a)]
        return hits, names

    def _push_start(self, game: dict) -> None:
        hits, names = self._seats(game)
        mid = ms_short_id(game["uuid"])
        players = game.get("players") or []
        bits: list = []
        rates: list = []
        suffixes: list = []
        haoyi = 0
        if len(names) == len(players) and players:
            three = game.get("three")
            if three is None:
                three = len(players) == 3
            # 每家一次 fetchAccountInfo + 一次 fetchAccountStatisticInfo：
            # 这线程本来就是轮询线程，慢一点不影响别处
            bits = self.client.seat_bits(
                players, bool(three), game.get("field") or "",
                int(game.get("peak_season_id") or 0),
                int(game.get("peak_category") or 0))
            rates = self.client.seat_rates(players, game.get("mode"))
            if _RATE_SOURCE == "sapk":
                field = str(game.get("field") or "")
                # 场次与安定都按当前场的单一 mode 取牌谱屋统计：
                # 玉=12、王座=16、金=15、银=11、铜=9、初心=8；比赛场取不到就是 0。
                field_mode = sapk_field_mode(field)
                bits, rates, suffixes, haoyi = self.client.seat_koromo(
                    players, bits, rates, bool(three), field_mode)
            else:
                # 雀魂数据源下也数一下雀豪一（三家发图开关与此数据源无关）
                haoyi = sum(1 for b in bits if "雀豪一" in b)
        text = room_start_text(mid, ms_field_label(game["field"]),
                               names, now_hm(), hits, bits, rates, suffixes)
        # extra：三家雀豪一发图信号，main 层按会话决定推哪张图
        extra = {"sanhaoyi": bool(_SANHAOYI_IMAGE and haoyi == 3)}
        self._notifier(text, set(game["accounts"]), game["field"], mid,
                       extra=extra)

    def _record_paused(self) -> bool:
        """牌谱路是否处在退避窗口内。退避只挡请求，不关路，到点自动恢复。"""
        return time.time() < self._record_pause_until

    def _record_break(self, err: str) -> None:
        """连续真错误：进入/延长退避。单次错误先累计，够数才暂停。"""
        self._record_fails += 1
        self._record_last_error = err
        if self._record_fails < self.RECORD_FAIL_LIMIT:
            return
        if not self._record_paused():
            # 新的一轮退避：从 base 起，下次翻倍
            self._record_backoff = self.RECORD_BACKOFF_BASE
        else:
            self._record_backoff = min(self.RECORD_BACKOFF_MAX,
                                       self._record_backoff * 2)
        self._record_pause_until = time.time() + self._record_backoff
        logger.info(f"[ms] 牌谱接口连续 {self._record_fails} 次报错（{err}），"
                    f"暂停 {int(self._record_backoff)} 秒后重试")

    def _try_record(self, uuid_str: str) -> Optional[dict]:
        """已结束对局的牌谱 head（含各家终局点数和段位分）；服务器还没给读就返回 None。"""
        if not self.record_detail or self._record_paused():
            return None
        try:
            rec = self.client.get_game_record(uuid_str)
        except MSRpcError as e:
            if e.code in self.RECORD_WAIT_CODES:
                # "还不能读"（进行中 / 牌谱未生成），跟权限没关系：这场读不到，下场接着试
                self._record_fails = 0
            else:
                self._record_break(str(e)[:120])
            return None
        except Exception as e:
            logger.debug(f"[ms] 牌谱拉取失败: {e}")
            return None
        # 读成功：整条路的失败计数和退避一起清零
        self._record_fails = 0
        self._record_pause_until = 0.0
        self._record_backoff = self.RECORD_BACKOFF_BASE
        self._record_last_error = ""
        head = rec.get("head") or {}
        if not head.get("players"):
            return None
        return head

    def _push_end(self, game: dict, head: Optional[dict] = None) -> None:
        mid = ms_short_id(game["uuid"])
        minutes = max(1, int((time.time() - game["start_ts"]) // 60))
        focus = self._seats(game)[0]
        if head is None:
            head = self._try_record(game["uuid"])
        if not head:
            # 没有完整牌谱就不发残缺终局：只有段位分、无名次点数的播报没有价值，
            # 还会占掉去重坑，和随后观战流/牌谱补上的完整版撞成两条。
            logger.info(f"[ms] 对局 {mid} 终局牌谱暂不可读，跳过播报，等后续补完整版")
            return
        players = head["players"]
        # 天外有天场：终局括号列报 MR 收支（`MR 1512 +12`）；普通场仍报段位分变化
        has_mr = any(ms_mr_value(p.get("final_mr")) > 0 for p in players)
        has_pt = any(abs(float(p.get("grading_score") or 0.0)) > 1e-6
                     for p in players)
        rows = rank_rows([(p.get("nickname") or "?",
                            int(p.get("final_point") or 0),
                            ms_mr_text(p.get("final_mr"), p.get("origin_mr"))
                            if has_mr
                            else float(p.get("grading_score") or 0.0))
                          for p in players])
        notes = [f"注: 用时{minutes}分，名次和点数取自终局牌谱"
                 + ("" if (has_pt or has_mr) else "，段位分未提供")]
        self._notifier(finish_text(mid, rows, focus, notes),
                       set(game["accounts"]), game["field"], mid)

