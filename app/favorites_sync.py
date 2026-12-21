"""MakerWorld 国内站收藏夹自动同步归档。

设计要点：
- 独立模块，不 import server，全部依赖通过回调注入，避免循环依赖。
- 收藏接口为社区逆向的非官方接口，响应形状未知：防御式解析 + 探测信息
  （probe_info）记录命中的 URL、HTTP 状态与响应形状摘要，便于先探测验证
  再启用。probe_info 与日志绝不包含 cookie/token 值。
- 首次轮询把全部收藏纳入待补队列（分批低频、每日上限、断点续跑）；
  之后新出现的收藏优先级高于首次补存队列。
- 取消收藏只会让模型不再出现在收藏列表中，本地归档与状态记录永不删除。
- 单个模型归档出现疑似 Cookie 失效/触发验证时只记录失败并继续下一个；
  连续 3 个模型都疑似验证失败才暂停本轮并通知，等待人工处理后
  resume / run-now。收藏列表拉取本身 401/403 仍立即暂停。
- 归档时间窗口（默认凌晨 2-8 点）：定时轮询照常拉收藏列表做 diff，
  但实际归档只在窗口内执行，窗口外新发现的收藏只入队；手动 run-now
  绕过窗口立即归档。后台线程会在窗口开始时刻唤醒，保证凌晨准时开跑。
- 所有时间计算（窗口判定、每日上限日期、next_start_at、last_poll_at 等）
  使用配置时区 favorites_sync.timezone（默认 Asia/Shanghai，zoneinfo），
  不依赖容器 TZ 环境变量——NAS 容器常为 UTC，否则凌晨窗口会整体偏移。
  时区加载失败时回退本地时间并记录日志。
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests

DEFAULT_FAVORITES_SYNC_CONFIG = {
    "enabled": False,
    "poll_interval_hours": 6,
    "daily_cap": 60,
    "min_interval_seconds": 120,
    "archive_window_start_hour": 2,
    "archive_window_end_hour": 8,
    "timezone": "Asia/Shanghai",
    "platform": "cn",
}

# 国内站 API base 候选（与 archiver.fetch_design_from_api 的候选风格一致：
# api.bambulab.cn 直连 /v1/...，makerworld.com.cn 经 /api 或 /makerworld/api 前缀）
CN_API_BASE_CANDIDATES = [
    "https://api.bambulab.cn",
    "https://makerworld.com.cn/api",
    "https://makerworld.com.cn/makerworld/api",
]

LISTLITE_PATH = "/v1/design-service/my/favorites/listlite"
# 实测（2026-12-18）：listlite 返回收藏夹列表 {default, download, printLater,
# total, hits:[{id,title,designCnt,isDefault,...}]}，hits 不是模型；
# 夹内模型需逐夹 GET /v1/design-service/favorites/{collectionId}。
COLLECTION_PATH = "/v1/design-service/favorites/{collection_id}"
SPECIAL_COLLECTION_KEYS = ("default", "download", "printLater")
_COLLECTION_REQUEST_INTERVAL = 0.7  # 逐夹请求间隔（秒），防频控
PROFILE_PATHS = [
    "/v1/design-user-service/my/profile",
    "/v1/user-service/my/profile",
]
FAVORITES_DESIGNS_PATH = "/v1/design-service/favorites/designs/{user_id}"

MODEL_URL_TEMPLATE = "https://makerworld.com.cn/zh/models/{design_id}"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MAX_ATTEMPTS = 3
AUTH_SUSPECTED_STREAK_LIMIT = 3
_PAGE_LIMIT = 100
_MAX_PAGES = 50

_AUTH_ERROR_KEYWORDS = (
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "cookie",
    "challenge",
    "cloudflare",
    "cf_clearance",
    "验证",
    "登录失效",
    "未登录",
)

_COLLECTION_HINT_KEYS = {
    "designcnt",
    "design_cnt",
    "designcount",
    "modelcount",
    "itemcount",
    "designscount",
    "design_count",
    "model_count",
    "item_count",
}


class FavoritesSyncError(RuntimeError):
    """收藏接口拉取失败。auth_suspected 表示疑似 Cookie 失效/需验证。"""

    def __init__(self, message: str, auth_suspected: bool = False, probe_info: Optional[dict] = None):
        super().__init__(message)
        self.auth_suspected = auth_suspected
        self.probe_info = probe_info or {}


def normalize_favorites_sync_config(raw) -> dict:
    cfg = dict(DEFAULT_FAVORITES_SYNC_CONFIG)
    if isinstance(raw, dict):
        cfg.update({k: raw[k] for k in cfg if k in raw})
    cfg["enabled"] = bool(cfg.get("enabled"))
    try:
        cfg["poll_interval_hours"] = float(cfg.get("poll_interval_hours") or 6)
    except (TypeError, ValueError):
        cfg["poll_interval_hours"] = 6.0
    cfg["poll_interval_hours"] = min(max(cfg["poll_interval_hours"], 0.25), 168.0)
    try:
        cfg["daily_cap"] = int(cfg.get("daily_cap") or 60)
    except (TypeError, ValueError):
        cfg["daily_cap"] = 60
    cfg["daily_cap"] = min(max(cfg["daily_cap"], 1), 500)
    try:
        cfg["min_interval_seconds"] = int(cfg.get("min_interval_seconds"))
    except (TypeError, ValueError):
        cfg["min_interval_seconds"] = 120
    cfg["min_interval_seconds"] = min(max(cfg["min_interval_seconds"], 0), 3600)
    for key, default in (
        ("archive_window_start_hour", 2),
        ("archive_window_end_hour", 8),
    ):
        try:
            hour = int(cfg.get(key))
        except (TypeError, ValueError):
            hour = default
        cfg[key] = min(max(hour, 0), 23)
    tz_name = str(cfg.get("timezone") or "").strip()
    cfg["timezone"] = tz_name or "Asia/Shanghai"
    # 目前仅支持国内站
    cfg["platform"] = "cn"
    return cfg


def is_in_archive_window(now: datetime, start_hour: int, end_hour: int) -> bool:
    """归档窗口判定（按整点小时，[start, end)）。

    start == end 表示全天不限；start > end 表示跨午夜窗口（如 23-5）。
    """
    if start_hour == end_hour:
        return True
    hour = now.hour
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def next_archive_window_start(
    now: datetime, start_hour: int, end_hour: int
) -> Optional[datetime]:
    """下一次窗口开始时刻；全天不限时返回 None。"""
    if start_hour == end_hour:
        return None
    candidate = now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


_TZ_CACHE: Dict[str, object] = {}


def resolve_timezone(name: str):
    """按 IANA 名称加载时区；失败返回 None（调用方回退本地时间）。

    结果缓存（含失败），避免每轮重复抛错。容器缺 tzdata 时
    ZoneInfo 会抛 ZoneInfoNotFoundError，此时回退本地时间。
    """
    key = str(name or "").strip() or "Asia/Shanghai"
    if key not in _TZ_CACHE:
        try:
            _TZ_CACHE[key] = ZoneInfo(key)
        except Exception:
            _TZ_CACHE[key] = None
    return _TZ_CACHE[key]


def _parse_cookies(cookie_str: str) -> Dict[str, str]:
    text = (cookie_str or "").strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    cookies = {}
    for part in text.split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            cookies[key.strip()] = value.strip()
    return cookies


def _extract_auth_token(raw_cookie: str) -> str:
    cookies = _parse_cookies(raw_cookie or "")
    return (
        cookies.get("token")
        or cookies.get("access_token")
        or cookies.get("accessToken")
        or ""
    )


def _sanitize_error(text, cookie: str = "") -> str:
    out = str(text or "").strip()
    if cookie:
        out = out.replace(cookie, "[cookie]")
        token = _extract_auth_token(cookie)
        if token:
            out = out.replace(token, "[token]")
    return out[:300]


def is_auth_error_text(text) -> bool:
    lowered = str(text or "").lower()
    return any(keyword in lowered for keyword in _AUTH_ERROR_KEYWORDS)


def _coerce_id(value) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, float):
        return str(int(value)) if value > 0 and value == int(value) else None
    if isinstance(value, str):
        text = value.strip()
        return text if text.isdigit() and int(text) > 0 else None
    return None


def _entry_design_id(entry) -> Optional[str]:
    direct = _coerce_id(entry)
    if direct:
        return direct
    if not isinstance(entry, dict):
        return None
    for key in ("designId", "design_id", "id"):
        found = _coerce_id(entry.get(key))
        if found:
            return found
    for key in ("design", "model", "item"):
        nested = entry.get(key)
        if isinstance(nested, dict):
            found = _entry_design_id(nested)
            if found:
                return found
    return None


def _looks_like_collection(entry) -> bool:
    """收藏夹（collection）条目而非模型条目的启发式判断。

    收藏夹通常带 designCount/modelCount 之类计数，或 type 标明 collection。
    误把收藏夹 ID 当模型 ID 归档是危险的，宁可判定为收藏夹跳过并在
    探测信息里标明，等待人工确认接口形状。
    """
    if not isinstance(entry, dict):
        return False
    keys = {str(k).lower() for k in entry.keys()}
    if keys & _COLLECTION_HINT_KEYS:
        # 同时带 designId 的条目更像模型，计数键可能是模型自身统计
        if not (_coerce_id(entry.get("designId")) or _coerce_id(entry.get("design_id"))):
            return True
    type_text = str(entry.get("type") or entry.get("kind") or "").lower()
    if "collection" in type_text:
        return True
    return False


_LIST_CONTAINER_KEYS = (
    "hits",
    "items",
    "list",
    "favorites",
    "designs",
    "records",
    "data",
    "result",
    "content",
)
_TOTAL_KEYS = ("total", "totalCount", "total_count", "count", "totalElements")


def summarize_shape(payload) -> dict:
    """响应形状摘要：只记类型/键名/字段名，绝不记值。"""
    if isinstance(payload, list):
        entry_keys = set()
        for entry in payload[:20]:
            if isinstance(entry, dict):
                entry_keys.update(str(k) for k in entry.keys())
        return {
            "top_type": "list",
            "length": len(payload),
            "entry_keys": sorted(entry_keys)[:40],
        }
    if isinstance(payload, dict):
        summary = {
            "top_type": "dict",
            "keys": sorted(str(k) for k in payload.keys())[:40],
        }
        for key in _TOTAL_KEYS:
            if isinstance(payload.get(key), (int, float)):
                summary["total"] = int(payload[key])
                break
        for key in _LIST_CONTAINER_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                summary["list_key"] = key
                summary["length"] = len(value)
                entry_keys = set()
                for entry in value[:20]:
                    if isinstance(entry, dict):
                        entry_keys.update(str(k) for k in entry.keys())
                summary["entry_keys"] = sorted(entry_keys)[:40]
                break
            if isinstance(value, dict):
                summary["nested_key"] = key
                summary["nested"] = summarize_shape(value)
                break
        return summary
    return {"top_type": type(payload).__name__}


def extract_favorite_ids(payload) -> Tuple[List[str], dict]:
    """从未知形状的收藏接口响应里提取 design ID 列表。

    返回 (ids, info)。info 含 recognized（形状是否可识别）、
    looks_like_collections、collection_like_count、shape 摘要、total。
    收藏夹形条目不会被当作模型 ID 返回。
    """
    info = {
        "recognized": False,
        "looks_like_collections": False,
        "collection_like_count": 0,
        "shape": summarize_shape(payload),
    }
    total = info["shape"].get("total")
    if total is None and isinstance(info["shape"].get("nested"), dict):
        total = info["shape"]["nested"].get("total")
    info["total"] = total

    entries = None
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        for key in _LIST_CONTAINER_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                entries = value
                break
            if isinstance(value, dict):
                nested_ids, nested_info = extract_favorite_ids(value)
                if nested_info.get("recognized"):
                    info.update(
                        recognized=True,
                        looks_like_collections=nested_info["looks_like_collections"],
                        collection_like_count=nested_info["collection_like_count"],
                    )
                    if info["total"] is None:
                        info["total"] = nested_info.get("total")
                    return nested_ids, info
        if entries is None and _entry_design_id(payload):
            entries = [payload]

    if entries is None:
        return [], info

    info["recognized"] = True
    ids: List[str] = []
    seen = set()
    collection_like = 0
    for entry in entries:
        if _looks_like_collection(entry):
            collection_like += 1
            continue
        design_id = _entry_design_id(entry)
        if design_id and design_id not in seen:
            seen.add(design_id)
            ids.append(design_id)
    info["collection_like_count"] = collection_like
    info["looks_like_collections"] = bool(entries) and collection_like == len(entries)
    return ids, info


_DESIGN_CNT_KEYS = ("designCnt", "designCount", "modelCount", "itemCount",
                    "designsCount", "design_cnt", "design_count")


def _collection_design_cnt(entry: dict) -> Optional[int]:
    for key in _DESIGN_CNT_KEYS:
        value = entry.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


def parse_collections(payload) -> List[dict]:
    """从 listlite 响应解析收藏夹列表（按 id 去重）。

    实测形状：{default, download, printLater, total,
    hits:[{id,title,titleTranslated,cover,designCover,designCnt,
    isDefault,status}]}。default/download/printLater 若为带 id 的
    收藏夹对象也纳入，与 hits 按 id 去重。只保留 id/标题/计数等
    非敏感字段。
    """
    collections: List[dict] = []
    seen = set()

    def _add(entry, source_key: str):
        if not isinstance(entry, dict):
            return
        cid = _coerce_id(entry.get("id")) or _coerce_id(entry.get("collectionId"))
        if not cid or cid in seen:
            return
        # 收藏夹条目应带 designCnt 等计数或 isDefault；无任何收藏夹特征
        # 的普通对象不当收藏夹，避免误判
        if _collection_design_cnt(entry) is None and "isDefault" not in entry \
                and source_key not in SPECIAL_COLLECTION_KEYS:
            return
        seen.add(cid)
        collections.append({
            "id": cid,
            "title": str(entry.get("title") or entry.get("name") or "")[:80],
            "design_cnt": _collection_design_cnt(entry),
            "is_default": bool(entry.get("isDefault")),
            "source_key": source_key,
        })

    def _walk(obj):
        if isinstance(obj, list):
            for entry in obj:
                _add(entry, "hits")
        elif isinstance(obj, dict):
            for key in SPECIAL_COLLECTION_KEYS:
                _add(obj.get(key), key)
            for key in _LIST_CONTAINER_KEYS:
                value = obj.get(key)
                if isinstance(value, list):
                    for entry in value:
                        _add(entry, key)
                elif isinstance(value, dict):
                    _walk(value)

    _walk(payload)
    return collections


def _has_list_container(payload, _depth: int = 0) -> bool:
    if _depth > 3:
        return False
    if isinstance(payload, list):
        return True
    if isinstance(payload, dict):
        for key in _LIST_CONTAINER_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return True
            if isinstance(value, dict) and _has_list_container(value, _depth + 1):
                return True
    return False


def extract_collection_design_ids(payload, collection_id: str) -> Tuple[List[str], dict]:
    """从单个收藏夹接口响应提取夹内模型 ID。

    防御式解析 hits/designs/list/items/data 等键与 id/designId/嵌套
    design；响应若只有收藏夹元数据（无列表），其自身 id 是收藏夹 ID，
    不能当模型 ID 返回。
    """
    ids, info = extract_favorite_ids(payload)
    if info.get("looks_like_collections") and not _has_list_container(payload):
        info["recognized"] = False
        return [], info
    if ids and not _has_list_container(payload):
        ids = [i for i in ids if i != str(collection_id)]
        if not ids:
            info["recognized"] = False
    return ids, info



def _extract_user_id(payload) -> Optional[str]:
    if isinstance(payload, dict):
        for key in ("userId", "user_id", "uid", "id"):
            found = _coerce_id(payload.get(key))
            if found:
                return found
        for key in ("data", "user", "profile", "result"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                found = _extract_user_id(nested)
                if found:
                    return found
    return None


def _build_headers(cookie: str) -> dict:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://makerworld.com.cn/",
        "User-Agent": BROWSER_UA,
        "Cookie": cookie,
    }
    token = _extract_auth_token(cookie)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_favorite_ids(
    cookie: str,
    session=None,
    timeout: int = 20,
    bases: Optional[List[str]] = None,
    sleep_fn=None,
) -> Tuple[List[str], dict]:
    """拉取全部收藏 design ID：listlite 拉收藏夹 -> 逐夹取模型 -> 去重汇总。

    实测 listlite 返回收藏夹列表而非模型（见 COLLECTION_PATH 注释）。
    单个收藏夹失败不中断整体（记入 probe_info.collection_errors），
    全部收藏夹失败才 fallback 到 favorites/designs/{userId} 分页。
    返回 (ids, probe_info)，count/designs_count 均为去重后模型数；
    全部失败抛 FavoritesSyncError，probe_info 含每次尝试的
    URL/状态/形状摘要（不含 cookie/token）。
    """
    cookie = (cookie or "").strip()
    if not cookie:
        raise FavoritesSyncError("未配置国内站 Cookie，请先在控制台保存 cn Cookie")
    sess = session or requests.Session()
    headers = _build_headers(cookie)
    base_list = [b.rstrip("/") for b in (bases or CN_API_BASE_CANDIDATES)]
    attempts: List[dict] = []
    saw_auth_status = False
    _sleep = sleep_fn or time.sleep

    def _get(url: str):
        nonlocal saw_auth_status
        try:
            resp = sess.get(url, headers=headers, timeout=timeout)
        except Exception as exc:  # 网络层失败，记录后试下一个候选
            attempts.append({"url": url, "error": _sanitize_error(exc, cookie)})
            return None, None
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (401, 403):
            saw_auth_status = True
        payload = None
        if status == 200:
            try:
                payload = resp.json()
            except Exception:
                payload = None
        return status, payload

    def _fetch_collection(base: str, coll: dict):
        """分页拉单个收藏夹内模型 ID。返回 (ids, summary, error_or_None)。"""
        cid = coll["id"]
        ids: List[str] = []
        seen = set()
        total = coll.get("design_cnt")
        summary = {
            "id": cid,
            "title": coll.get("title") or "",
            "design_cnt": coll.get("design_cnt"),
            "source_key": coll.get("source_key") or "",
            "parsed_count": 0,
            "shape": None,
            "status": None,
        }
        page_ok = False
        last_error = None
        for page in range(_MAX_PAGES):
            offset = page * _PAGE_LIMIT
            url = (
                f"{base}{COLLECTION_PATH.format(collection_id=cid)}"
                f"?offset={offset}&limit={_PAGE_LIMIT}"
            )
            status, payload = _get(url)
            if page == 0 and (status is None or status != 200 or payload is None):
                # 带分页参数失败时，无参数再试一次（接口可能不支持分页参数）
                bare_url = f"{base}{COLLECTION_PATH.format(collection_id=cid)}"
                attempts.append({"url": url, "status": status,
                                 "collection_id": cid})
                _sleep(_COLLECTION_REQUEST_INTERVAL)
                status, payload = _get(bare_url)
                url = bare_url
            summary["status"] = status
            if status is None or status != 200 or payload is None:
                last_error = f"收藏夹 {cid} 接口返回 {status}"
                attempts.append({"url": url, "status": status,
                                 "collection_id": cid})
                break
            page_ids, info = extract_collection_design_ids(payload, cid)
            if page == 0 and not info["recognized"] and "?" in url:
                bare_url = f"{base}{COLLECTION_PATH.format(collection_id=cid)}"
                attempts.append({"url": url, "status": status,
                                 "collection_id": cid,
                                 "shape": info["shape"], "parsed_count": 0})
                _sleep(_COLLECTION_REQUEST_INTERVAL)
                status, payload = _get(bare_url)
                url = bare_url
                summary["status"] = status
                if status is None or status != 200 or payload is None:
                    last_error = f"收藏夹 {cid} 接口返回 {status}"
                    attempts.append({"url": url, "status": status,
                                     "collection_id": cid})
                    break
                page_ids, info = extract_collection_design_ids(payload, cid)
            summary["shape"] = info["shape"]
            attempts.append({
                "url": url, "status": status, "collection_id": cid,
                "shape": info["shape"], "parsed_count": len(page_ids),
            })
            if not info["recognized"]:
                last_error = f"收藏夹 {cid} 响应形状未识别"
                break
            page_ok = True
            if info.get("total") is not None:
                total = info["total"]
            new_on_page = 0
            for design_id in page_ids:
                if design_id not in seen:
                    seen.add(design_id)
                    ids.append(design_id)
                    new_on_page += 1
            if total is not None and len(ids) >= total:
                break
            if new_on_page == 0 or len(page_ids) < _PAGE_LIMIT:
                break
            _sleep(_COLLECTION_REQUEST_INTERVAL)
        summary["parsed_count"] = len(ids)
        if not page_ok:
            return [], summary, last_error or f"收藏夹 {cid} 拉取失败"
        return ids, summary, None

    # 1) listlite 拉收藏夹，逐夹取模型
    for base in base_list:
        url = f"{base}{LISTLITE_PATH}"
        status, payload = _get(url)
        if status is None:
            continue
        if status != 200 or payload is None:
            attempts.append({"url": url, "status": status})
            continue
        collections = parse_collections(payload)
        design_cnt_sum = sum(
            c["design_cnt"] for c in collections if c.get("design_cnt")
        )
        attempts.append({
            "url": url, "status": status,
            "shape": summarize_shape(payload),
            "collections_count": len(collections),
            "design_cnt_sum": design_cnt_sum,
            "looks_like_collections": bool(collections),
        })
        if not collections:
            continue
        all_ids: List[str] = []
        seen_all = set()
        summaries: List[dict] = []
        collection_errors: List[dict] = []
        ok_collections = 0
        for idx, coll in enumerate(collections):
            if idx > 0:
                _sleep(_COLLECTION_REQUEST_INTERVAL)
            coll_ids, summary, error = _fetch_collection(base, coll)
            summaries.append(summary)
            if error:
                collection_errors.append(
                    {"collection_id": coll["id"], "title": coll.get("title") or "",
                     "error": _sanitize_error(error, cookie)}
                )
                continue
            ok_collections += 1
            for design_id in coll_ids:
                if design_id not in seen_all:
                    seen_all.add(design_id)
                    all_ids.append(design_id)
        if ok_collections > 0:
            probe = {
                "ok": True,
                "endpoint": "listlite+collections",
                "url": url,
                "status": status,
                "count": len(all_ids),
                "designs_count": len(all_ids),
                "collections_count": len(collections),
                "design_cnt_sum": design_cnt_sum,
                "total": design_cnt_sum,
                "collections": summaries,
                "collection_errors": collection_errors,
                "shape": summarize_shape(payload),
                "attempts": attempts,
            }
            return all_ids, probe
        # 全部收藏夹失败：继续试下一个 base，最后 fallback 分页接口

    # 2) fallback：profile 取 userId 后分页拉收藏模型列表
    for base in base_list:
        user_id = None
        for profile_path in PROFILE_PATHS:
            url = f"{base}{profile_path}"
            status, payload = _get(url)
            if status is None:
                continue
            attempts.append(
                {
                    "url": url,
                    "status": status,
                    "shape": summarize_shape(payload) if payload is not None else None,
                }
            )
            if status == 200 and payload is not None:
                user_id = _extract_user_id(payload)
                if user_id:
                    break
        if not user_id:
            continue

        ids: List[str] = []
        seen = set()
        total = None
        page_ok = False
        last_shape = None
        for page in range(_MAX_PAGES):
            offset = page * _PAGE_LIMIT
            url = (
                f"{base}{FAVORITES_DESIGNS_PATH.format(user_id=user_id)}"
                f"?offset={offset}&limit={_PAGE_LIMIT}"
            )
            status, payload = _get(url)
            if status is None:
                break
            if status != 200 or payload is None:
                attempts.append({"url": url, "status": status})
                break
            page_ids, info = extract_favorite_ids(payload)
            last_shape = info["shape"]
            attempts.append(
                {
                    "url": url,
                    "status": status,
                    "shape": info["shape"],
                    "parsed_count": len(page_ids),
                    "looks_like_collections": info["looks_like_collections"],
                }
            )
            if not info["recognized"] or info["looks_like_collections"]:
                break
            page_ok = True
            if info.get("total") is not None:
                total = info["total"]
            new_on_page = 0
            for design_id in page_ids:
                if design_id not in seen:
                    seen.add(design_id)
                    ids.append(design_id)
                    new_on_page += 1
            if total is not None and len(ids) >= total:
                break
            if new_on_page == 0 or len(page_ids) < _PAGE_LIMIT:
                break
            _sleep(_COLLECTION_REQUEST_INTERVAL)
        if page_ok:
            probe = {
                "ok": True,
                "endpoint": "favorites/designs",
                "url": f"{base}{FAVORITES_DESIGNS_PATH.format(user_id=user_id)}",
                "status": 200,
                "count": len(ids),
                "designs_count": len(ids),
                "collections_count": 0,
                "design_cnt_sum": None,
                "total": total,
                "collections": [],
                "collection_errors": [],
                "shape": last_shape,
                "attempts": attempts,
            }
            return ids, probe

    probe = {"ok": False, "attempts": attempts}
    if saw_auth_status:
        raise FavoritesSyncError(
            "收藏接口返回 401/403，疑似 Cookie 失效或触发验证，请更新国内站 Cookie 后重试",
            auth_suspected=True,
            probe_info=probe,
        )
    raise FavoritesSyncError(
        "收藏接口探测失败：所有候选地址均未返回可识别的收藏列表（详见探测信息）",
        probe_info=probe,
    )


def scan_local_archived_ids(download_dir) -> set:
    """扫描 download_dir/*/meta.json 的 id 字段，坏文件容错跳过。"""
    ids = set()
    root = Path(download_dir) if download_dir else None
    if root is None or not root.is_dir():
        return ids
    try:
        children = list(root.iterdir())
    except OSError:
        return ids
    for child in children:
        meta_path = child / "meta.json"
        try:
            if not meta_path.is_file():
                continue
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            design_id = _coerce_id(data.get("id"))
            if design_id:
                ids.add(design_id)
    return ids


def _empty_state() -> dict:
    return {
        "items": {},
        "last_poll_at": "",
        "last_error": "",
        "daily": {"date": "", "count": 0},
        "initial_poll_done": False,
        "paused_reason": "",
        "auth_suspected_streak": 0,
        "last_favorites_count": 0,
        "last_probe": {},
        "backfill_completed_notified": False,
    }


class FavoritesSyncService:
    """收藏夹同步服务。回调注入：

    - cookie_getter() -> str：返回国内站 cookie 串，无可用时返回 "" 或抛错
    - archive_fn(url) -> dict：执行单个模型归档（内部串行/cookie failover）
    - notify_fn(title, detail)：发送提醒
    - config_getter() -> dict：favorites_sync 配置（原始 dict 即可，内部归一化）
    - download_dir_getter() -> str/Path：本地模型库目录
    - state_path：状态文件路径（config/favorites_sync_state.json）
    - fetch_fn(cookie) -> (ids, probe)：可注入以便测试，默认 fetch_favorite_ids
    """

    def __init__(
        self,
        cookie_getter: Callable[[], str],
        archive_fn: Callable[[str], dict],
        notify_fn: Callable[[str, str], None],
        logger,
        config_getter: Callable[[], dict],
        download_dir_getter: Callable[[], object],
        state_path,
        fetch_fn: Optional[Callable[[str], Tuple[List[str], dict]]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Optional[Callable[[], datetime]] = None,
        initial_delay_seconds: float = 180,
    ):
        self._cookie_getter = cookie_getter
        self._archive_fn = archive_fn
        self._notify_fn = notify_fn
        self._logger = logger
        self._config_getter = config_getter
        self._download_dir_getter = download_dir_getter
        self._state_path = Path(state_path)
        self._fetch_fn = fetch_fn or (lambda cookie: fetch_favorite_ids(cookie))
        self._sleep_fn = sleep_fn
        # 默认取带时区的 UTC 当前时刻，再换算到配置时区；不依赖容器 TZ。
        # 注入的假时钟若返回 naive datetime，视为配置时区的墙钟时间。
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._tz_fallback_logged = set()
        self._initial_delay_seconds = max(float(initial_delay_seconds or 0), 0)

        self._state_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running_round = False
        self._state = self._load_state()

    # ---------- 配置 / 状态 ----------

    def config(self) -> dict:
        try:
            raw = self._config_getter() or {}
        except Exception:
            raw = {}
        return normalize_favorites_sync_config(raw)

    def _load_state(self) -> dict:
        state = _empty_state()
        try:
            if self._state_path.is_file():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in state:
                        if key in data:
                            state[key] = data[key]
        except Exception as exc:
            self._log("warning", "收藏同步状态文件读取失败，使用空状态: %s", exc)
        if not isinstance(state.get("items"), dict):
            state["items"] = {}
        if not isinstance(state.get("daily"), dict):
            state["daily"] = {"date": "", "count": 0}
        try:
            state["auth_suspected_streak"] = max(
                int(state.get("auth_suspected_streak") or 0), 0
            )
        except (TypeError, ValueError):
            state["auth_suspected_streak"] = 0
        return state

    def _save_state_locked(self):
        """原子写状态文件：临时文件 + os.replace。调用方须持有 _state_lock。"""
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._state_path.with_name(
            f"{self._state_path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
        )
        tmp_path.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp_path, self._state_path)

    def _log(self, level: str, msg: str, *args):
        logger = self._logger
        if logger is None:
            return
        fn = getattr(logger, level, None) or getattr(logger, "info", None)
        if fn:
            try:
                fn(msg, *args)
            except Exception:
                pass

    def _notify(self, title: str, detail: str):
        try:
            self._notify_fn(title, detail)
        except Exception as exc:
            self._log("warning", "收藏同步通知发送失败: %s", exc)

    def _now(self, cfg: Optional[dict] = None) -> datetime:
        """配置时区下的当前时刻。

        now_fn 返回 aware 时间时换算到配置时区；返回 naive 时视为
        配置时区的墙钟时间（测试假时钟）。配置时区加载失败时回退
        本地时间（aware 转本地，naive 原样）并记录一次日志。
        """
        cfg = cfg or self.config()
        tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
        tz = resolve_timezone(tz_name)
        raw = self._now_fn()
        if tz is None:
            if tz_name not in self._tz_fallback_logged:
                self._tz_fallback_logged.add(tz_name)
                self._log(
                    "warning",
                    "收藏同步时区 %s 加载失败（缺 tzdata？），回退本地时间",
                    tz_name,
                )
            return raw.astimezone() if raw.tzinfo is not None else raw
        if raw.tzinfo is None:
            return raw.replace(tzinfo=tz)
        return raw.astimezone(tz)

    def _now_iso(self, cfg: Optional[dict] = None) -> str:
        return self._now(cfg).isoformat(timespec="seconds")

    def _counts_locked(self) -> dict:
        counts = {"archived": 0, "existing": 0, "pending": 0, "failed": 0}
        for item in self._state["items"].values():
            status = str((item or {}).get("status") or "")
            if status in counts:
                counts[status] += 1
        counts["favorites_total"] = int(self._state.get("last_favorites_count") or 0) or len(
            self._state["items"]
        )
        counts["known_items"] = len(self._state["items"])
        return counts

    def archive_window_status(self, cfg: Optional[dict] = None) -> dict:
        cfg = cfg or self.config()
        start = int(cfg["archive_window_start_hour"])
        end = int(cfg["archive_window_end_hour"])
        now = self._now(cfg)
        nxt = next_archive_window_start(now, start, end)
        return {
            "start_hour": start,
            "end_hour": end,
            "timezone": str(cfg.get("timezone") or "Asia/Shanghai"),
            "timezone_fallback": resolve_timezone(cfg.get("timezone")) is None,
            "all_day": start == end,
            "in_window": is_in_archive_window(now, start, end),
            "next_start_at": nxt.isoformat(timespec="seconds") if nxt else "",
        }

    def status(self) -> dict:
        with self._state_lock:
            counts = self._counts_locked()
            return {
                "config": self.config(),
                "archive_window": self.archive_window_status(),
                "counts": counts,
                "running": self._running_round,
                "thread_alive": bool(self._thread and self._thread.is_alive()),
                "last_poll_at": self._state.get("last_poll_at") or "",
                "last_error": self._state.get("last_error") or "",
                "paused_reason": self._state.get("paused_reason") or "",
                "auth_suspected_streak": int(
                    self._state.get("auth_suspected_streak") or 0
                ),
                "daily": dict(self._state.get("daily") or {}),
                "initial_poll_done": bool(self._state.get("initial_poll_done")),
                "last_probe": self._state.get("last_probe") or {},
            }

    # ---------- 探测 ----------

    def probe(self) -> dict:
        """只拉收藏列表验证接口，不归档、不改队列。"""
        try:
            cookie = (self._cookie_getter() or "").strip()
        except Exception as exc:
            return {"ok": False, "error": _sanitize_error(exc), "count": 0, "probe": {}}
        if not cookie:
            return {
                "ok": False,
                "error": "未配置国内站 Cookie，请先在控制台保存 cn Cookie 后再探测",
                "count": 0,
                "probe": {},
            }
        try:
            ids, probe_info = self._fetch_fn(cookie)
        except FavoritesSyncError as exc:
            with self._state_lock:
                self._state["last_probe"] = exc.probe_info or {}
                self._state["last_error"] = _sanitize_error(exc, cookie)
                self._save_state_locked()
            return {
                "ok": False,
                "error": _sanitize_error(exc, cookie),
                "auth_suspected": bool(exc.auth_suspected),
                "count": 0,
                "probe": exc.probe_info or {},
            }
        except Exception as exc:
            return {"ok": False, "error": _sanitize_error(exc, cookie), "count": 0, "probe": {}}
        with self._state_lock:
            self._state["last_probe"] = probe_info
            self._state["last_favorites_count"] = len(ids)
            self._save_state_locked()
        return {"ok": True, "count": len(ids), "probe": probe_info}

    # ---------- 同步一轮 ----------

    def run_once(self, reason: str = "scheduled") -> dict:
        if not self._run_lock.acquire(blocking=False):
            with self._state_lock:
                streak = int(self._state.get("auth_suspected_streak") or 0)
            return {
                "ok": False,
                "skipped": "already_running",
                "auth_suspected_streak": streak,
            }
        self._running_round = True
        try:
            return self._run_once_locked(reason)
        finally:
            self._running_round = False
            self._run_lock.release()

    def _run_once_locked(self, reason: str) -> dict:
        cfg = self.config()
        summary = {
            "ok": True,
            "reason": reason,
            "favorites_total": 0,
            "new_found": 0,
            "archived": 0,
            "failed": 0,
            "pending_remaining": 0,
            "skipped_daily_cap": 0,
            "skipped_outside_window": 0,
            "archive_window": self.archive_window_status(cfg),
            "paused_reason": "",
            "auth_suspected_streak": 0,
            "error": "",
        }

        with self._state_lock:
            paused = str(self._state.get("paused_reason") or "")
            summary["auth_suspected_streak"] = int(
                self._state.get("auth_suspected_streak") or 0
            )
            if paused and reason == "scheduled":
                summary.update(ok=False, skipped="paused", paused_reason=paused)
                return summary
            if reason == "manual":
                # 人工立即同步视为已处理暂停原因（如已更新 Cookie），
                # 清暂停与连续疑似验证失败计数后重试。
                self._state["paused_reason"] = ""
                self._state["auth_suspected_streak"] = 0
                summary["auth_suspected_streak"] = 0
                self._save_state_locked()

        try:
            cookie = (self._cookie_getter() or "").strip()
        except Exception as exc:
            cookie = ""
            summary["error"] = _sanitize_error(exc)
        if not cookie:
            error = summary["error"] or "未配置国内站 Cookie，请先在控制台保存 cn Cookie"
            self._pause_with_notify("cookie_missing", error)
            summary.update(ok=False, error=error, paused_reason="cookie_missing")
            return summary

        try:
            favorite_ids, probe_info = self._fetch_fn(cookie)
        except FavoritesSyncError as exc:
            error = _sanitize_error(exc, cookie)
            with self._state_lock:
                self._state["last_probe"] = exc.probe_info or {}
                self._state["last_error"] = error
                self._save_state_locked()
            if exc.auth_suspected:
                self._pause_with_notify("auth_suspected", error)
                summary["paused_reason"] = "auth_suspected"
            summary.update(ok=False, error=error)
            return summary
        except Exception as exc:
            error = _sanitize_error(exc, cookie)
            with self._state_lock:
                self._state["last_error"] = error
                self._save_state_locked()
            summary.update(ok=False, error=error)
            return summary

        summary["favorites_total"] = len(favorite_ids)
        local_ids = scan_local_archived_ids(self._download_dir_getter())
        now_iso = self._now_iso()

        with self._state_lock:
            state = self._state
            state["last_poll_at"] = now_iso
            state["last_probe"] = probe_info
            state["last_favorites_count"] = len(favorite_ids)
            state["last_error"] = ""
            is_initial_poll = not state.get("initial_poll_done")
            items = state["items"]
            new_found = 0
            for design_id in favorite_ids:
                item = items.get(design_id)
                if design_id in local_ids:
                    if item is None:
                        items[design_id] = {
                            "status": "existing",
                            "attempts": 0,
                            "last_error": "",
                            "first_seen_at": now_iso,
                            "archived_at": "",
                            "priority": 0,
                        }
                    elif item.get("status") in ("pending", "failed"):
                        item["status"] = "existing"
                        item["last_error"] = ""
                    continue
                if item is None:
                    items[design_id] = {
                        "status": "pending",
                        "attempts": 0,
                        "last_error": "",
                        "first_seen_at": now_iso,
                        "archived_at": "",
                        # 首次轮询的存量收藏是补存队列；之后新出现的收藏优先
                        "priority": 0 if is_initial_poll else 1,
                    }
                    new_found += 1
                # 已知条目（archived/pending/failed/existing）保持原状态；
                # 取消收藏的条目不在 favorite_ids 中出现，永不删除。
            state["initial_poll_done"] = True
            summary["new_found"] = new_found
            had_pending_at_start = any(
                (it or {}).get("status") == "pending" for it in items.values()
            )
            self._save_state_locked()

        # 队列：新收藏（priority 高）优先，其次按首次发现时间
        with self._state_lock:
            queue = [
                design_id
                for design_id, item in self._state["items"].items()
                if (item or {}).get("status") == "pending"
            ]
            queue.sort(
                key=lambda did: (
                    -int(self._state["items"][did].get("priority") or 0),
                    str(self._state["items"][did].get("first_seen_at") or ""),
                    did,
                )
            )

        daily_cap = cfg["daily_cap"]
        min_interval = cfg["min_interval_seconds"]
        window_start = int(cfg["archive_window_start_hour"])
        window_end = int(cfg["archive_window_end_hour"])
        # 手动 run-now 绕过窗口立即归档；定时轮次只在窗口内归档，
        # 窗口外只做上面的 diff 入队。归档中跨出窗口：当前模型完成后
        # 在取下一个之前停下。
        bypass_window = reason == "manual"
        attempted_this_round = 0
        auth_paused = False

        def _outside_window() -> bool:
            return not bypass_window and not is_in_archive_window(
                self._now(cfg), window_start, window_end
            )

        for design_id in queue:
            if self._stop_event.is_set():
                break
            if _outside_window():
                summary["skipped_outside_window"] = len(queue) - attempted_this_round
                break
            with self._state_lock:
                item = self._state["items"].get(design_id)
                if not item or item.get("status") != "pending":
                    continue

            if attempted_this_round > 0 and min_interval > 0:
                self._sleep_fn(min_interval)
                if _outside_window():
                    summary["skipped_outside_window"] = (
                        len(queue) - attempted_this_round
                    )
                    break

            with self._state_lock:
                daily = self._state.setdefault("daily", {"date": "", "count": 0})
                today = self._now(cfg).strftime("%Y-%m-%d")
                if daily.get("date") != today:
                    daily["date"] = today
                    daily["count"] = 0
                if int(daily.get("count") or 0) >= daily_cap:
                    summary["skipped_daily_cap"] = len(queue) - attempted_this_round
                    break
                item = self._state["items"].get(design_id)
                if not item or item.get("status") != "pending":
                    continue
                daily["count"] = int(daily.get("count") or 0) + 1
                self._save_state_locked()

            attempted_this_round += 1
            url = MODEL_URL_TEMPLATE.format(design_id=design_id)
            self._log("info", "收藏同步归档模型 %s", design_id)
            missing_3mf = False
            try:
                result = self._archive_fn(url) or {}
                missing = result.get("missing_3mf") or []
                if missing:
                    missing_3mf = True
                    raise RuntimeError(
                        f"模型 {design_id} 归档存在 {len(missing)} 个 3MF 下载失败，"
                        "疑似 Cookie 触发验证"
                    )
            except Exception as exc:
                error = _sanitize_error(exc, cookie)
                auth_suspected = missing_3mf or is_auth_error_text(error)
                with self._state_lock:
                    item = self._state["items"].get(design_id) or {}
                    item["attempts"] = int(item.get("attempts") or 0) + 1
                    item["last_error"] = error
                    item["status"] = (
                        "failed" if item["attempts"] >= MAX_ATTEMPTS else "pending"
                    )
                    self._state["items"][design_id] = item
                    self._state["last_error"] = error
                    if auth_suspected:
                        self._state["auth_suspected_streak"] = (
                            int(self._state.get("auth_suspected_streak") or 0) + 1
                        )
                    summary["auth_suspected_streak"] = int(
                        self._state.get("auth_suspected_streak") or 0
                    )
                    self._save_state_locked()
                summary["failed"] += 1
                self._log("warning", "收藏同步归档失败 %s: %s", design_id, error)
                if (
                    auth_suspected
                    and summary["auth_suspected_streak"]
                    >= AUTH_SUSPECTED_STREAK_LIMIT
                ):
                    self._pause_with_notify(
                        "auth_suspected",
                        error,
                        auth_suspected_streak=summary["auth_suspected_streak"],
                    )
                    summary["paused_reason"] = "auth_suspected"
                    auth_paused = True
                    break
                continue

            with self._state_lock:
                item = self._state["items"].get(design_id) or {}
                item["status"] = "archived"
                item["archived_at"] = self._now_iso()
                item["last_error"] = ""
                self._state["items"][design_id] = item
                self._state["auth_suspected_streak"] = 0
                summary["auth_suspected_streak"] = 0
                self._save_state_locked()
            summary["archived"] += 1

        with self._state_lock:
            counts = self._counts_locked()
            summary["pending_remaining"] = counts["pending"]
            backfill_just_completed = (
                had_pending_at_start
                and counts["pending"] == 0
                and not self._state.get("backfill_completed_notified")
            )
            if backfill_just_completed:
                self._state["backfill_completed_notified"] = True
                self._save_state_locked()
            summary["counts"] = counts

        changed = (
            summary["new_found"] > 0
            or summary["archived"] > 0
            or summary["failed"] > 0
            or backfill_just_completed
        )
        if changed and not auth_paused:
            if backfill_just_completed and counts["failed"] == 0:
                title = "收藏夹补存完成"
            else:
                title = "收藏夹同步完成一轮"
            detail = (
                f"收藏总数 {summary['favorites_total']}，本轮新增发现 {summary['new_found']}，"
                f"归档成功 {summary['archived']}，失败 {summary['failed']}，"
                f"剩余待补 {summary['pending_remaining']}，失败待处理 {counts['failed']}。"
            )
            if summary["skipped_daily_cap"]:
                detail += f"已达每日上限 {daily_cap}，其余明日继续。"
            if summary["skipped_outside_window"]:
                win = summary["archive_window"]
                detail += (
                    f"当前不在归档窗口（{win['start_hour']}:00-{win['end_hour']}:00）内，"
                    f"{summary['skipped_outside_window']} 个待补将在窗口内归档"
                    f"（下次窗口 {win['next_start_at']}）。"
                )
            self._notify(title, detail)
        return summary

    def _pause_with_notify(
        self,
        reason: str,
        error: str,
        auth_suspected_streak: Optional[int] = None,
    ):
        detail = error
        if auth_suspected_streak:
            detail = (
                f"连续 {auth_suspected_streak} 个模型归档出现疑似 Cookie/验证失败，"
                f"已暂停整轮同步。最近错误：{error}"
            )
        with self._state_lock:
            already = str(self._state.get("paused_reason") or "") == reason
            self._state["paused_reason"] = reason
            self._state["last_error"] = detail
            self._save_state_locked()
        if not already:
            self._notify(
                "收藏夹同步已暂停",
                f"{detail}。处理后在控制台点「立即同步」或恢复同步即可继续，"
                "本地已归档模型不受影响。",
            )

    # ---------- 控制 ----------

    def pause(self):
        with self._state_lock:
            self._state["paused_reason"] = "manual"
            self._save_state_locked()

    def resume(self):
        with self._state_lock:
            self._state["paused_reason"] = ""
            self._state["auth_suspected_streak"] = 0
            self._save_state_locked()
        self._wake_event.set()

    def reset_failed(self) -> int:
        reset = 0
        with self._state_lock:
            for item in self._state["items"].values():
                if (item or {}).get("status") == "failed":
                    item["status"] = "pending"
                    item["attempts"] = 0
                    item["last_error"] = ""
                    reset += 1
            if reset:
                self._save_state_locked()
        return reset

    def run_now(self) -> dict:
        """异步触发一轮同步：绕过归档窗口，受同样每日上限/间隔约束。"""
        if self._running_round:
            return {"ok": False, "skipped": "already_running"}
        with self._state_lock:
            self._state["auth_suspected_streak"] = 0
            self._save_state_locked()
        thread = threading.Thread(
            target=self.run_once,
            kwargs={"reason": "manual"},
            name="favorites-sync-manual",
            daemon=True,
        )
        thread.start()
        return {"ok": True, "started": True}

    # ---------- 后台线程 ----------

    def should_run(self) -> bool:
        return bool(self.config().get("enabled"))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="favorites-sync", daemon=True
        )
        self._thread.start()
        self._log("info", "收藏夹同步后台线程已启动")

    def stop(self):
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None

    def sync_with_config(self):
        if self.should_run():
            self.start()
        else:
            self.stop()

    def _loop(self):
        # 启动后延迟首跑，避免与服务启动抢资源；resume 可提前唤醒
        if self._initial_delay_seconds > 0:
            self._wake_event.wait(timeout=self._initial_delay_seconds)
            self._wake_event.clear()
        while not self._stop_event.is_set():
            if self.should_run():
                try:
                    self.run_once(reason="scheduled")
                except Exception as exc:
                    self._log("warning", "收藏同步轮询异常: %s", _sanitize_error(exc))
            cfg = self.config()
            wait_seconds = cfg["poll_interval_hours"] * 3600
            # 窗口外时提前在窗口开始时刻唤醒，保证凌晨准时开跑，
            # 不必等下一个轮询周期（轮询本身仍按 poll_interval 做 diff）
            now = self._now(cfg)
            nxt = next_archive_window_start(
                now,
                int(cfg["archive_window_start_hour"]),
                int(cfg["archive_window_end_hour"]),
            )
            if nxt is not None and not is_in_archive_window(
                now,
                int(cfg["archive_window_start_hour"]),
                int(cfg["archive_window_end_hour"]),
            ):
                until_window = (nxt - now).total_seconds()
                if until_window > 0:
                    wait_seconds = min(wait_seconds, until_window)
            self._wake_event.wait(timeout=wait_seconds)
            self._wake_event.clear()
