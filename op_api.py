# -*- coding: utf-8 -*-
"""
op_api.py — OpenProject REST API 封裝
相容 Python 3.8.10+

提供 get_all_users(), get_work_packages(filters), get_projects() 等方法。
當 API 尚未連線時，會自動使用內建假資料 (DEMO_MODE)，方便本機開發。

真實 API 回傳的 HAL+JSON 巢狀結構會被正規化為平面 dict，
讓 dashboard.py 可以統一使用 wp["assignee_id"] 等欄位。
"""

import datetime
import random
import sys
from typing import Any, Dict, List, Optional

VERSION = "4.0.0"  # 2026-07-01 處級：多群組聯集 + 專案效益自訂欄位 + 專案 createdAt

import json as _json
import urllib.request
import urllib.error
import base64

from config_mgr import get_base_url, get_api_key, get_group_id, get_group_ids

# ---------------------------------------------------------------------------
# 模式切換：若 base_url / api_key 未設定，自動進入 DEMO 模式
# ---------------------------------------------------------------------------

def _is_demo_mode() -> bool:
    url = get_base_url()
    key = get_api_key()
    return (not url) or (not key) or ("example.com" in url)


# ---------------------------------------------------------------------------
# Status 對照表快取 — 動態判斷「已結案」
# ---------------------------------------------------------------------------

_status_cache = None  # type: Optional[Dict[int, Dict[str, Any]]]


def _load_status_map() -> Dict[int, Dict[str, Any]]:
    """取得 {status_id: {"name": ..., "is_closed": bool}} 對照表。"""
    global _status_cache
    if _status_cache is not None:
        return _status_cache

    if _is_demo_mode():
        # Demo 模式：內建預設對照
        _status_cache = {
            1:  {"name": "New",         "is_closed": False},
            2:  {"name": "In Progress", "is_closed": False},
            3:  {"name": "On Hold",     "is_closed": False},
            4:  {"name": "Confirmed",   "is_closed": False},
            5:  {"name": "Scheduled",   "is_closed": False},
            10: {"name": "Closed",      "is_closed": True},
            11: {"name": "Rejected",    "is_closed": True},
        }
        return _status_cache

    try:
        data = _api_get("statuses", {"pageSize": 200})
        elements = data.get("_embedded", {}).get("elements", [])
        _status_cache = {}
        for s in elements:
            sid = s.get("id")
            if sid is not None:
                _status_cache[sid] = {
                    "name": s.get("name", ""),
                    "is_closed": bool(s.get("isClosed", False)),
                }
        print("[op_api] 已載入 {} 種狀態定義".format(len(_status_cache)), file=sys.stderr)
        for sid, sinfo in sorted(_status_cache.items()):
            print("  status[{}] = '{}' isClosed={}".format(
                sid, sinfo['name'], sinfo['is_closed']), file=sys.stderr)
        return _status_cache
    except Exception as e:
        print("[op_api] 無法載入 statuses: {}".format(e), file=sys.stderr)
        # fallback: 保守預設
        _status_cache = {}
        return _status_cache


def _is_status_closed(status_id, status_name=""):
    # type: (Optional[int], str) -> bool
    """判斷某個 status 是否為已結案。"""
    smap = _load_status_map()
    if status_id and status_id in smap:
        return smap[status_id]["is_closed"]
    # fallback: 用名稱猜測（多語系）
    if status_name:
        lower = status_name.lower()
        return any(kw in lower for kw in ("closed", "rejected", "cancelled",
                                           "已結案", "已拒絕", "取消", "完成",
                                           "done", "resolved", "abgeschlossen",
                                           "fermé", "terminé"))
    return False


def clear_status_cache():
    # type: () -> None
    """清除 status / type 快取，強制下次重新載入。"""
    global _status_cache, _type_cache
    _status_cache = None
    _type_cache = None


# ---------------------------------------------------------------------------
# Type 對照表快取 — 動態判斷「里程碑」
# ---------------------------------------------------------------------------

_type_cache = None  # type: Optional[Dict[int, Dict[str, Any]]]

_MILESTONE_KEYWORDS = ("milestone", "里程碑", "meilenstein", "jalon")


def _load_type_map() -> Dict[int, Dict[str, Any]]:
    """取得 {type_id: {"name": ..., "is_milestone": bool}} 對照表。"""
    global _type_cache
    if _type_cache is not None:
        return _type_cache

    if _is_demo_mode():
        _type_cache = {}
        return _type_cache

    try:
        data = _api_get("types", {"pageSize": 200})
        elements = data.get("_embedded", {}).get("elements", [])
        _type_cache = {}
        for t in elements:
            tid = t.get("id")
            if tid is not None:
                name = t.get("name", "")
                is_ms = bool(t.get("isMilestone", False))
                # fallback: 名稱關鍵字判斷
                if not is_ms and name:
                    is_ms = any(kw in name.lower() for kw in _MILESTONE_KEYWORDS)
                _type_cache[tid] = {
                    "name": name,
                    "is_milestone": is_ms,
                }
        print("[op_api] 已載入 {} 種類型定義".format(len(_type_cache)), file=sys.stderr)
        for tid, tinfo in sorted(_type_cache.items()):
            print("  type[{}] = '{}' isMilestone={}".format(
                tid, tinfo['name'], tinfo['is_milestone']), file=sys.stderr)
        return _type_cache
    except Exception as e:
        print("[op_api] 無法載入 types: {}".format(e), file=sys.stderr)
        _type_cache = {}
        return _type_cache


def _is_type_milestone(type_id, type_name=""):
    # type: (Optional[int], str) -> bool
    """判斷某個 type 是否為里程碑。"""
    tmap = _load_type_map()
    if type_id and type_id in tmap:
        return tmap[type_id]["is_milestone"]
    # fallback: 名稱關鍵字
    if type_name:
        return any(kw in type_name.lower() for kw in _MILESTONE_KEYWORDS)
    return False


# ---------------------------------------------------------------------------
# 真實 API 呼叫（使用標準庫 urllib）
# ---------------------------------------------------------------------------

def _sanitize_surrogates(text):
    # type: (str) -> str
    """移除字串中的 Unicode surrogate 字元（\ud800-\udfff）。

    OpenProject API 偶爾回傳含有無效 surrogate 的 JSON；
    若直接 .encode('utf-8') 會拋出 UnicodeEncodeError: surrogates not allowed。
    此函數透過 encode→decode roundtrip 將 surrogate 替換為 U+FFFD（�）。
    """
    try:
        text.encode("utf-8")
        return text          # 正常字串，直接回傳
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text.encode("utf-8", errors="surrogatepass") \
                   .decode("utf-8", errors="replace")


def _api_get(endpoint, params=None):
    # type: (str, Optional[Dict[str, Any]]) -> Any
    """對 OpenProject 發送 GET 並回傳 JSON。"""
    base = get_base_url().rstrip("/")
    url = "{}/api/v3/{}".format(base, endpoint.lstrip("/"))

    # 組裝 query string
    if params:
        from urllib.parse import urlencode
        url = "{}?{}".format(url, urlencode(params))

    # HTTP Basic Auth: user="apikey", password=<api_key>
    credentials = base64.b64encode("apikey:{}".format(get_api_key()).encode()).decode()
    req = urllib.request.Request(url, headers={
        "Content-Type": "application/json",
        "Authorization": "Basic {}".format(credentials),
    })

    with urllib.request.urlopen(req, timeout=30) as resp:
        raw_bytes = resp.read()
        # 防禦 surrogate：先以 surrogatepass 解碼，再清理
        text = raw_bytes.decode("utf-8", errors="surrogatepass")
        text = _sanitize_surrogates(text)
        return _json.loads(text)


def _api_get_all_pages(endpoint, params=None):
    # type: (str, Optional[Dict[str, Any]]) -> List[Dict[str, Any]]
    """自動分頁取得所有 elements。

    效能：先取第 1 頁得知 total，再以執行緒平行抓取其餘頁面（原為序列，
    大量資料時是主要瓶頸）。回傳順序與序列版一致。
    """
    if params is None:
        params = {}
    params.setdefault("pageSize", 200)
    page_size = int(params.get("pageSize", 200)) or 200

    # 第 1 頁（同時取得 total 以計算總頁數）
    p0 = dict(params)
    p0["offset"] = 1
    data = _api_get(endpoint, p0)
    all_elements = list(data.get("_embedded", {}).get("elements", []))  # type: List[Dict[str, Any]]
    total = data.get("total", 0)
    if not all_elements or len(all_elements) >= total:
        return all_elements

    import math
    import concurrent.futures
    n_pages = int(math.ceil(total / float(page_size)))
    rest_offsets = list(range(2, n_pages + 1))

    def _fetch_page(off):
        pp = dict(params)
        pp["offset"] = off
        d = _api_get(endpoint, pp)
        return off, d.get("_embedded", {}).get("elements", [])

    results = {}  # type: Dict[int, List[Dict[str, Any]]]
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for off, els in ex.map(_fetch_page, rest_offsets):
                results[off] = els
    except Exception:
        # 平行失敗時退回序列，確保穩定
        for off in rest_offsets:
            if off not in results:
                _, els = _fetch_page(off)
                results[off] = els
    for off in rest_offsets:
        all_elements.extend(results.get(off, []))
    return all_elements


# ---------------------------------------------------------------------------
# 從 HAL+JSON href 提取 ID
# ---------------------------------------------------------------------------

def _href_id(links, key):
    # type: (Dict, str) -> Optional[int]
    """從 _links.key.href 解析末尾數字 ID，如 /api/v3/users/5 → 5。"""
    obj = links.get(key)
    if not obj:
        return None
    href = obj.get("href") or ""
    if not href or href == "null":
        return None
    part = href.rsplit("/", 1)[-1]
    try:
        return int(part)
    except (ValueError, TypeError):
        return None


def _href_title(links, key):
    # type: (Dict, str) -> str
    """從 _links.key.title 取得顯示名稱。"""
    obj = links.get(key)
    if not obj:
        return ""
    val = obj.get("title") or ""
    return _sanitize_surrogates(val) if val else ""


# ---------------------------------------------------------------------------
# 正規化：將 OpenProject HAL+JSON 轉為平面 dict
# ---------------------------------------------------------------------------

def _normalize_user(raw):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """
    將 API 回傳的 User HAL+JSON 正規化為平面 dict。
    API 格式: { "id": 5, "name": "...", "login": "...", "email": "...",
                "lastLoginOn": "2026-02-10T..." (或 "_links" 內) }
    """
    last_login = raw.get("lastLoginOn") or raw.get("last_login_on") or ""
    if last_login and "T" in last_login:
        last_login = last_login.split("T")[0]
    return {
        "id": raw.get("id"),
        "name": raw.get("name", ""),
        "email": raw.get("email", ""),
        "login": raw.get("login", ""),
        "last_login_on": last_login,
    }


def _normalize_wp(raw):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """
    將 API 回傳的 WorkPackage HAL+JSON 正規化為平面 dict。
    真實 API 回傳:
      - subject, startDate, dueDate, estimatedTime (ISO 8601 duration "PT8H")
      - _links.assignee.href / .title
      - _links.status.href / .title
      - _links.type.title
      - _links.project.title / .href
      - updatedAt, createdAt (ISO 8601 datetime)
    新增: is_closed (bool) — 從 /api/v3/statuses 動態對照
    """
    links = raw.get("_links", {})

    # ────── 工時欄位解析 ──────
    # ★ v3.4.1 修正：不再 fallback 到 derived 欄位。
    #   OpenProject UI「工時」= estimatedTime（自身值），「耗時」= spentTime（自身值）。
    #   derivedEstimatedTime = 含子任務的彙總，若 fallback 會造成父子重複加總。
    #   derived 值仍保留在獨立欄位供頁面參考顯示，但不影響加總計算。

    # estimatedTime → 「工時 / Work」（自身預估）
    est_hours = 0.0
    est_raw = raw.get("estimatedTime") or raw.get("estimated_hours")
    if est_raw:
        est_hours = _parse_iso_duration_hours(est_raw)

    # derivedEstimatedTime → 「總工時 / Total work」（自身 + 子任務彙總）
    derived_est_hours = 0.0
    derived_est_raw = raw.get("derivedEstimatedTime")
    if derived_est_raw:
        derived_est_hours = _parse_iso_duration_hours(derived_est_raw)

    # spentTime → 「耗時 / Spent time」（已記錄的工時）
    # ★ 注意：需要 "View time entries" 權限，若 API Key 沒有此權限會回傳 null
    spent_hours = 0.0
    spent_raw = raw.get("spentTime") or raw.get("spent_hours")
    if spent_raw:
        spent_hours = _parse_iso_duration_hours(spent_raw)

    # remainingTime → 「剩餘工時 / Remaining work」（自身值）
    remaining_hours = 0.0
    remaining_raw = raw.get("remainingTime") or raw.get("remaining_hours")
    if remaining_raw:
        remaining_hours = _parse_iso_duration_hours(remaining_raw)

    # derivedRemainingTime → 「總剩餘工時 / Total remaining work」
    derived_rem_hours = 0.0
    derived_rem_raw = raw.get("derivedRemainingTime")
    if derived_rem_raw:
        derived_rem_hours = _parse_iso_duration_hours(derived_rem_raw)

    # percentageDone → 「完成百分比 / % Complete」（自身值）
    percent_done = raw.get("percentageDone") or raw.get("percent_done") or 0
    if percent_done is None:
        percent_done = 0

    # derivedPercentageDone → 「總完成百分比 / Total % Complete」
    derived_pct = raw.get("derivedPercentageDone")
    if derived_pct is None:
        derived_pct = 0

    # 日期欄位（API 回傳 "2026-02-10" 或 "2026-02-10T12:00:00Z"）
    def _clean_date(val):
        # type: (Any) -> str
        s = str(val or "")
        if s and "T" in s:
            s = s.split("T")[0]
        return s if s and s != "None" else ""

    def _clean_datetime(val):
        # type: (Any) -> str
        s = str(val or "")
        if s and "T" in s:
            s = s.split("T")[0]
        return s if s and s != "None" else ""

    status_id = _href_id(links, "status") or raw.get("status_id")
    status_name = _href_title(links, "status") or raw.get("status", "")

    # ★ 判斷 is_closed 的優先順序：
    # 1) _embedded.status.isClosed（API 回傳時直接附帶，最可靠）
    # 2) status_map 查表（用 status_id 比對 /api/v3/statuses 快取）
    # 3) 名稱 fallback（英文/中文關鍵字猜測）
    # 4) Demo 資料 fallback
    embedded_status = raw.get("_embedded", {}).get("status", {})
    if "isClosed" in embedded_status:
        is_closed = bool(embedded_status["isClosed"])
        # 同時從 embedded 補充 status_id / status_name
        if not status_id and embedded_status.get("id"):
            status_id = embedded_status["id"]
        if not status_name and embedded_status.get("name"):
            status_name = embedded_status["name"]
    else:
        is_closed = _is_status_closed(status_id, status_name)

    # 對於 Demo 資料（已有 status 文字但無 _links/_embedded），也做 fallback
    if not status_id and not embedded_status and raw.get("status"):
        is_closed = raw.get("status") in ("Closed", "Rejected")

    # 如果 raw 本身已帶 is_closed（Demo 資料），優先使用
    if "is_closed" in raw and not links and not embedded_status:
        is_closed = raw["is_closed"]

    # ★ 判斷 is_milestone：
    # 1) _embedded.type.isMilestone（最可靠）
    # 2) type_map 查表
    # 3) 名稱 fallback
    type_id = _href_id(links, "type")
    type_name = _href_title(links, "type") or raw.get("type", "")
    embedded_type = raw.get("_embedded", {}).get("type", {})
    if "isMilestone" in embedded_type:
        is_milestone = bool(embedded_type["isMilestone"])
    else:
        is_milestone = _is_type_milestone(type_id, type_name)
    # Demo 資料 fallback
    if not links and not embedded_type and raw.get("type"):
        is_milestone = any(kw in raw["type"].lower() for kw in _MILESTONE_KEYWORDS)

    return {
        "id": raw.get("id"),
        "subject": _sanitize_surrogates(raw.get("subject", "") or ""),
        "type": type_name,
        "is_milestone": is_milestone,
        "status": status_name,
        "status_id": status_id,
        "is_closed": is_closed,
        "assignee_id": _href_id(links, "assignee") or raw.get("assignee_id"),
        "assignee_name": _href_title(links, "assignee") or raw.get("assignee_name", ""),
        "author_id": _href_id(links, "author") or raw.get("author_id"),
        "author_name": _href_title(links, "author") or raw.get("author_name", ""),
        "project_id": _href_id(links, "project") or raw.get("project_id"),
        "project_name": _href_title(links, "project") or raw.get("project_name", ""),
        "start_date": _clean_date(raw.get("startDate") or raw.get("start_date")
                                    or raw.get("date")),
        "due_date": _clean_date(raw.get("dueDate") or raw.get("due_date")
                                   or raw.get("date")),
        "estimated_hours": est_hours,
        "spent_hours": spent_hours,
        "remaining_hours": remaining_hours,
        "percent_done": int(percent_done),
        # ★ v3.4.1: derived 欄位（含子任務彙總），供頁面選擇性顯示
        "derived_estimated_hours": derived_est_hours,
        "derived_remaining_hours": derived_rem_hours,
        "derived_percent_done": int(derived_pct),
        "updated_at": _clean_datetime(raw.get("updatedAt") or raw.get("updated_at")),
        "created_at": _clean_datetime(raw.get("createdAt") or raw.get("created_at")),
    }


def _parse_iso_duration_hours(s):
    # type: (Any) -> float
    """
    將 ISO 8601 Duration 轉為小時數。
    例: "PT8H" → 8.0, "PT1H30M" → 1.5, "P1D" → 8.0 (以 8h/day 計)
    若已經是數字則直接回傳。
    """
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip()
    if not s or s in ("None", "null"):
        return 0.0
    # 若不是 ISO 格式，嘗試直接解析為 float
    if not s.startswith("P"):
        try:
            return float(s)
        except ValueError:
            return 0.0
    total = 0.0
    # 去掉 P, 拆 T
    s = s[1:]  # 去掉 'P'
    day_part = ""
    time_part = ""
    if "T" in s:
        day_part, time_part = s.split("T", 1)
    else:
        day_part = s
    # Days / Weeks
    import re
    for match in re.finditer(r"(\d+(?:\.\d+)?)([DWMY])", day_part):
        val = float(match.group(1))
        unit = match.group(2)
        if unit == "D":
            total += val * 8.0
        elif unit == "W":
            total += val * 40.0
    # Hours / Minutes / Seconds
    for match in re.finditer(r"(\d+(?:\.\d+)?)([HMS])", time_part):
        val = float(match.group(1))
        unit = match.group(2)
        if unit == "H":
            total += val
        elif unit == "M":
            total += val / 60.0
        elif unit == "S":
            total += val / 3600.0
    return round(total, 2)


# ---------------------------------------------------------------------------
# Activities（Journal 日誌）— 取得工作包的變更/留言/附件歷程
# ---------------------------------------------------------------------------

def get_wp_activities(wp_id: int) -> List[Dict[str, Any]]:
    """取得單一工作包的所有 Activities（journal entries）。

    回傳正規化後的 list:
    [{"id", "wp_id", "user_id", "user_name",
      "type"(Activity/Activity::Comment), "comment", "details",
      "created_at", "updated_at"}, ...]
    """
    if _is_demo_mode():
        return []
    try:
        elements = _api_get_all_pages(
            "work_packages/{}/activities".format(wp_id))
        results = []
        for act in elements:
            links = act.get("_links", {})
            user_href = links.get("user", {})
            user_name = user_href.get("title", "") if user_href else ""
            user_id = None
            if user_href and user_href.get("href"):
                try:
                    user_id = int(user_href["href"].rsplit("/", 1)[-1])
                except (ValueError, IndexError):
                    pass
            # comment: Formattable {format, raw, html}
            comment_obj = act.get("comment", {})
            comment_text = ""
            if isinstance(comment_obj, dict):
                comment_text = comment_obj.get("raw", "") or ""
            elif isinstance(comment_obj, str):
                comment_text = comment_obj
            comment_text = _sanitize_surrogates(comment_text)

            # details: array of Formattable — 每筆描述一個欄位變更
            details_raw = act.get("details", [])
            detail_texts = []
            for d in details_raw:
                if isinstance(d, dict):
                    detail_texts.append(_sanitize_surrogates(
                        d.get("raw", "") or d.get("html", "") or ""))
                elif isinstance(d, str):
                    detail_texts.append(_sanitize_surrogates(d))

            created = str(act.get("createdAt", "") or "")
            updated = str(act.get("updatedAt", "") or "")

            results.append({
                "id": act.get("id"),
                "wp_id": wp_id,
                "type": act.get("_type", "Activity"),
                "user_id": user_id,
                "user_name": user_name,
                "comment": comment_text,
                "details": " | ".join(detail_texts),
                "created_at": created,
                "updated_at": updated,
            })
        return results
    except Exception as e:
        print("[op_api] 無法取得 WP#{} activities: {}".format(wp_id, e),
              file=sys.stderr)
        return []


def get_activities_for_wps(wp_ids: List[int]) -> List[Dict[str, Any]]:
    """批次取得多個工作包的 Activities。"""
    all_acts = []  # type: List[Dict[str, Any]]
    for wp_id in wp_ids:
        acts = get_wp_activities(wp_id)
        all_acts.extend(acts)
    return all_acts


# ---------------------------------------------------------------------------
# Attachments（附件）— 取得工作包的附件清單與下載
# ---------------------------------------------------------------------------

def get_wp_attachments(wp_id: int) -> List[Dict[str, Any]]:
    """取得單一工作包的所有附件。

    回傳 [{"id", "fileName", "fileSize", "contentType",
           "description", "author_name", "author_id",
           "download_url", "created_at"}, ...]
    """
    if _is_demo_mode():
        return []
    try:
        data = _api_get("work_packages/{}/attachments".format(wp_id))
        elements = data.get("_embedded", {}).get("elements", [])
        results = []
        for att in elements:
            links = att.get("_links", {})
            author = links.get("author", {})
            author_name = author.get("title", "") if author else ""
            author_id = None
            if author and author.get("href"):
                try:
                    author_id = int(author["href"].rsplit("/", 1)[-1])
                except (ValueError, IndexError):
                    pass
            dl = links.get("downloadLocation", {})
            download_url = dl.get("href", "") if dl else ""
            # description is Formattable
            desc_obj = att.get("description", {})
            desc_text = ""
            if isinstance(desc_obj, dict):
                desc_text = desc_obj.get("raw", "") or ""
            elif isinstance(desc_obj, str):
                desc_text = desc_obj
            created = str(att.get("createdAt", "") or "")
            results.append({
                "id": att.get("id"),
                "wp_id": wp_id,
                "fileName": att.get("fileName", ""),
                "fileSize": att.get("fileSize", 0),
                "contentType": att.get("contentType", ""),
                "description": desc_text,
                "author_name": author_name,
                "author_id": author_id,
                "download_url": download_url,
                "created_at": created,
            })
        return results
    except Exception as e:
        print("[op_api] 無法取得 WP#{} attachments: {}".format(wp_id, e),
              file=sys.stderr)
        return []


def download_attachment_binary(url: str) -> Optional[bytes]:
    """下載附件二進位檔案內容。url 為 downloadLocation.href。"""
    if not url or _is_demo_mode():
        return None
    try:
        # downloadLocation.href 可能是相對路徑（如 /api/v3/attachments/123/content）
        # 需要補上 base_url
        if url.startswith("/"):
            base = get_base_url().rstrip("/")
            url = "{}{}".format(base, url)
        credentials = base64.b64encode(
            "apikey:{}".format(get_api_key()).encode()).decode()
        req = urllib.request.Request(url, headers={
            "Authorization": "Basic {}".format(credentials),
        })
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except Exception as e:
        print("[op_api] 附件下載失敗 {}: {}".format(url, e), file=sys.stderr)
        return None


def get_attachments_for_wps(wp_ids: List[int]) -> List[Dict[str, Any]]:
    """批次取得多個工作包的附件。"""
    all_atts = []  # type: List[Dict[str, Any]]
    for wp_id in wp_ids:
        atts = get_wp_attachments(wp_id)
        all_atts.extend(atts)
    return all_atts


# ---------------------------------------------------------------------------
# 真實 API 方法
# ---------------------------------------------------------------------------

def _real_get_all_groups() -> List[Dict[str, Any]]:
    """取得所有群組清單（id + name）。"""
    try:
        elements = _api_get_all_pages("groups")
        return [{"id": g.get("id"), "name": g.get("name", "")} for g in elements]
    except Exception as e:
        print("[op_api] 無法取得群組清單: {}".format(e), file=sys.stderr)
        return []


def _real_get_all_users() -> List[Dict[str, Any]]:
    elements = _api_get_all_pages("users")
    return [_normalize_user(u) for u in elements]


def _real_get_projects() -> List[Dict[str, Any]]:
    # 取回全部分頁並正規化：保留 created_at + custom_fields（部門 customField8 / 效益 customField3）。
    # 先前只取單頁 pageSize=200 且未正規化，導致 build_model 讀不到部門與效益。
    elements = _api_get_all_pages("projects", {"pageSize": 200})
    return [_normalize_project(p) for p in elements]


def _normalize_project(raw):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """將 project HAL+JSON 正規化：保留 id/name/identifier + created_at + custom_fields。

    OpenProject v3 的專案自訂欄位：數值/文字/布林型直接以頂層 customFieldN 純量出現
    （布林為 True/False，因 bool 是 int 子類故一併擷取）；formattable 型為 {"raw": ...}；
    清單/enum 型（如專案類別）在 _links 內以 {href,title} 呈現，於下方 _links 迴圈處理。
    """
    created = str(raw.get("createdAt") or raw.get("created_at") or raw.get("createdOn") or "")
    if created and "T" in created:
        created = created.split("T")[0]
    custom_fields = {}  # type: Dict[str, Any]
    for k, v in raw.items():
        if not k.startswith("customField"):
            continue
        if isinstance(v, dict):
            # formattable 型 {"raw": ...}
            if "raw" in v:
                custom_fields[k] = v.get("raw")
        elif isinstance(v, (int, float, str)) or v is None:
            custom_fields[k] = v
    # 清單/enum/單選 型自訂欄位：值在 _links.customFieldN（單值 {title}；多值 [ {title},... ]）
    links = raw.get("_links", {}) or {}
    for k, v in links.items():
        if not k.startswith("customField") or k in custom_fields:
            continue
        if isinstance(v, list):
            titles = [_sanitize_surrogates(x.get("title") or "") for x in v
                      if isinstance(x, dict) and x.get("title")]
            if titles:
                custom_fields[k] = "、".join(titles)
        elif isinstance(v, dict):
            title = _href_title(links, k)
            if title:
                custom_fields[k] = title
    # 專案狀態（OpenProject project status）：_links.status = {href:.../project_statuses/<code>, title:<譯名>}
    st = links.get("status") or {}
    status_title = _sanitize_surrogates(st.get("title") or "")
    status_href = st.get("href") or ""
    status_code = status_href.rsplit("/", 1)[-1] if status_href else ""
    return {
        "id": raw.get("id"),
        "name": _sanitize_surrogates(raw.get("name", "") or ""),
        "identifier": raw.get("identifier", ""),
        "created_at": created,
        "custom_fields": custom_fields,
        "status": status_title,      # 例：進度良好 / 已中止 / 已完成
        "status_code": status_code,  # 例：on_track / discontinued / finished
    }


def get_project_benefit(project, field_key):
    # type: (Dict[str, Any], str) -> float
    """從正規化後的 project 取指定自訂欄位的數值效益，缺值/無法解析回傳 0.0。"""
    if not field_key:
        return 0.0
    val = (project.get("custom_fields") or {}).get(field_key)
    if val in (None, ""):
        return 0.0
    try:
        # 專案效益為數值欄位；容忍千分位逗號
        return float(str(val).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


def _real_get_project_custom_fields():
    # type: () -> List[Dict[str, Any]]
    """從 /projects/schema 取得數值型（Integer/Float）專案自訂欄位，供設定頁挑選。"""
    try:
        data = _api_get("projects/schema")
        result = []  # type: List[Dict[str, Any]]
        for key, spec in data.items():
            if not key.startswith("customField") or not isinstance(spec, dict):
                continue
            ftype = spec.get("type", "")
            if ftype not in ("Integer", "Float"):
                continue
            result.append({
                "key": key,
                "label": _sanitize_surrogates(spec.get("name", key) or key),
                "type": ftype,
            })
        return result
    except Exception as e:
        print("[op_api] 無法取得 projects/schema: {}".format(e), file=sys.stderr)
        # 退回：掃描第一個可存取專案的 custom_fields key（無標籤）
        try:
            projs = get_projects_accessible()
            for p in projs:
                cf = p.get("custom_fields") or {}
                if cf:
                    return [{"key": k, "label": k, "type": "Number"} for k in cf.keys()]
        except Exception:
            pass
        return []


def _real_get_group_members(group_id: str) -> List[int]:
    """從 OpenProject API 取得指定 Group 的成員 ID 清單。"""
    try:
        data = _api_get("groups/{}".format(group_id))
        members = data.get("_links", {}).get("members", [])
        # 從 member href 解析 user id, 格式如 /api/v3/users/5
        ids = []
        for m in members:
            href = m.get("href", "")
            if "/users/" in href:
                uid = href.rsplit("/", 1)[-1]
                try:
                    ids.append(int(uid))
                except ValueError:
                    pass
        return ids
    except Exception as e:
        print("[op_api] 無法取得群組 {} 成員: {}".format(group_id, e), file=sys.stderr)
        return []


def _real_get_work_packages(filters: Optional[List[Dict]] = None) -> List[Dict[str, Any]]:
    """
    filters: OpenProject filter JSON 格式
    例如: [{"status":{"operator":"o","values":[]}}]

    ★ 重要：OpenProject API 預設只回傳「開放狀態」的工作包。
      儀表板需要看到所有狀態（含已結案），所以預設帶
      [{"status":{"operator":"*","values":[]}}] 取消隱式 filter。
    """
    # 確保 status 對照表已載入（normalize 時需要 is_closed）
    smap = _load_status_map()
    print("[op_api] status_map: {} 筆 (ids: {})".format(
        len(smap), list(smap.keys())[:10]), file=sys.stderr)

    # ★ 預設取得所有狀態（含已結案），除非呼叫端明確指定 filters
    if filters is None:
        filters = [{"status": {"operator": "*", "values": []}}]

    params = {"pageSize": 500}  # type: Dict[str, Any]
    params["filters"] = _json.dumps(filters)
    elements = _api_get_all_pages("work_packages", params)
    print("[op_api] 取得 {} 筆工作包 (含所有狀態)".format(len(elements)), file=sys.stderr)

    # ★ v3.4.1 工時欄位診斷 — 列出前 5 筆 WP 的原始工時欄位，方便與 OpenProject UI 比對
    for i, e in enumerate(elements[:5]):
        print("[op_api] ★ 工時診斷 WP#{}: estimatedTime={!r} derivedEstimatedTime={!r} "
              "spentTime={!r} remainingTime={!r} derivedRemainingTime={!r} "
              "percentageDone={!r} derivedPercentageDone={!r}".format(
            e.get("id"),
            e.get("estimatedTime"), e.get("derivedEstimatedTime"),
            e.get("spentTime"),
            e.get("remainingTime"), e.get("derivedRemainingTime"),
            e.get("percentageDone"), e.get("derivedPercentageDone")),
            file=sys.stderr)

    if elements:
        e0 = elements[0]
        _ls = e0.get("_links", {}).get("status", {})
        print("[op_api] 第1筆 WP _links.status = {}".format(_ls), file=sys.stderr)
    result = [_normalize_wp(wp) for wp in elements]
    # ★ 里程碑 date 欄位診斷 — 列出前幾筆里程碑的原始日期欄位
    ms_raw = [e for e in elements if e.get("_embedded", {}).get("type", {}).get("isMilestone")
              or "milestone" in (e.get("_links", {}).get("type", {}).get("title", "") or "").lower()]
    for m in ms_raw[:3]:
        print("[op_api] ★ 里程碑原始日期: id={} subject={!r} date={!r} startDate={!r} dueDate={!r}".format(
            m.get("id"), m.get("subject", "")[:30],
            m.get("date"), m.get("startDate"), m.get("dueDate")),
            file=sys.stderr)
    if result:
        r0 = result[0]
        print("[op_api] 正規化後第1筆: status='{}' status_id={} is_closed={}".format(
            r0.get('status'), r0.get('status_id'), r0.get('is_closed')),
            file=sys.stderr)
        # ★ 統計 is_closed 分布，方便診斷
        n_closed = sum(1 for r in result if r.get('is_closed'))
        n_open = sum(1 for r in result if not r.get('is_closed'))
        print("[op_api] is_closed 分布: True={} False={} / 共 {} 筆".format(
            n_closed, n_open, len(result)), file=sys.stderr)
        # 檢查第一筆原始資料是否有 _embedded.status
        if elements:
            e0_emb = elements[0].get('_embedded', {}).get('status', {})
            print("[op_api] 首筆 _embedded.status = {}".format(
                {k: v for k, v in e0_emb.items() if k in ('id','name','isClosed')} if e0_emb else 'N/A'),
                file=sys.stderr)
    return result


# ---------------------------------------------------------------------------
# DEMO 假資料生成 —— 開發 / 展示用
# ---------------------------------------------------------------------------

_TODAY = datetime.date.today()

_DEMO_GROUPS = [
    {"id": 7, "name": "研發部"},
    {"id": 8, "name": "行銷部"},
    {"id": 9, "name": "專案管理辦公室 (PMO)"},
]

# 模擬團隊成員
_DEMO_USERS = [
    {"id": 1, "name": "王大明", "email": "wang@example.com",  "login": "wang",  "last_login_on": str(_TODAY)},
    {"id": 2, "name": "李小華", "email": "li@example.com",    "login": "li",    "last_login_on": str(_TODAY - datetime.timedelta(days=1))},
    {"id": 3, "name": "張美玲", "email": "zhang@example.com", "login": "zhang", "last_login_on": str(_TODAY)},
    {"id": 4, "name": "陳志偉", "email": "chen@example.com",  "login": "chen",  "last_login_on": str(_TODAY - datetime.timedelta(days=3))},
    {"id": 5, "name": "林雅婷", "email": "lin@example.com",   "login": "lin",   "last_login_on": str(_TODAY)},
]

# 專案跨越多個年份與效益值，讓「專案完成率（逐年）」與「效益完成率（逐月）」在 DEMO 有意義
# custom_fields（DEMO）：customField1=產出效益(省錢)、customField2=人力節省(省人)、
#   customField9=e-project(布林)、customField10=專案類別(清單)。刻意讓四類（兩者/省錢/省人/其他）
#   與多個類別、部分 e-project 都出現，供圓餅圖 / 勾選 / 分頁測試。
_DEMO_PROJECTS = [
    {"id": 101, "name": "ERP 升級專案",   "identifier": "erp-upgrade",    "created_at": "2024-02-10", "custom_fields": {"customField1": 1200, "customField2": 30, "customField9": True,  "customField10": "系統建置"}},
    {"id": 102, "name": "官網改版",        "identifier": "website-revamp", "created_at": "2025-06-01", "custom_fields": {"customField1": 800,  "customField2": 0,  "customField9": True,  "customField10": "流程優化"}},
    {"id": 103, "name": "資安強化計畫",    "identifier": "security-plan",  "created_at": "2025-01-15", "custom_fields": {"customField1": 0,    "customField2": 45, "customField9": False, "customField10": "資安"}},
    {"id": 104, "name": "行動 App 開發",   "identifier": "mobile-app",     "created_at": "2026-03-01", "custom_fields": {"customField1": 2000, "customField2": 60, "customField9": True,  "customField10": "AI自動化"}},
    {"id": 105, "name": "資料倉儲整併",    "identifier": "dw-merge",       "created_at": "2024-09-20", "custom_fields": {"customField1": 0,    "customField2": 0,  "customField9": False, "customField10": "流程優化"}},
]

# DEMO：各部門（Group）成員各異，且部分重疊，用來驗證多群組聯集去重
#   選 {7,8} → 聯集成員 [1,2,3,4]（user 3 去重）
_DEMO_GROUP_MEMBERS = {7: [1, 2, 3], 8: [3, 4], 9: [5]}

_STATUSES = ["New", "In Progress", "Closed", "Rejected", "On Hold"]
_TYPES = ["Task", "Task", "Task", "Bug", "Feature", "Milestone"]


def _random_date(start_offset: int, end_offset: int) -> str:
    delta = random.randint(start_offset, end_offset)
    return str(_TODAY + datetime.timedelta(days=delta))


def _generate_demo_work_packages() -> List[Dict[str, Any]]:
    """產生約 50 筆模擬工作包，涵蓋所有 KPI 情境。

    每個 KPI 至少 2-5 筆資料：
      - 今日到期:     4 筆
      - 逾期未結:     6 筆 (含里程碑 3 筆)
      - 滯留任務:     5 筆 (In Progress + updated > 7天前)
      - 本週到期:     5 筆
      - 未指派:       4 筆 (assignee = None)
      - 無工時估算:   3 筆 (estimated_hours = 0, 非 Milestone)
      - 已結案:       8 筆
      - 一般開放任務: 填滿至 ~50 筆
    """
    _d = datetime.timedelta
    wps = []  # type: List[Dict[str, Any]]
    wp_id = 1000

    def _wp(subject, wp_type, status, assignee_idx, proj_idx,
            due_offset, updated_offset, est_hours=None, unassigned=False):
        # type: (str, str, str, int, int, int, int, ..., bool) -> Dict[str, Any]
        nonlocal wp_id
        wp_id += 1
        user = _DEMO_USERS[assignee_idx % len(_DEMO_USERS)]
        proj = _DEMO_PROJECTS[proj_idx % len(_DEMO_PROJECTS)]
        due = str(_TODAY + _d(days=due_offset))
        updated = str(_TODAY + _d(days=updated_offset))
        start = str(_TODAY + _d(days=due_offset - 14))
        hours = est_hours if est_hours is not None else round(4.0 + (wp_id % 7) * 2.3, 1)
        if wp_type == "Milestone":
            hours = 0.0
        is_closed = status in ("Closed", "Rejected")
        # Demo: 模擬已投入工時和完成百分比
        if is_closed:
            _spent = hours  # 結案 → 已投入 = 預估
            _remaining = 0.0
            _pct = 100
        elif hours > 0:
            _ratio = round(0.1 + (wp_id % 8) * 0.1, 2)  # 10%~90% 隨機比例
            _spent = round(hours * _ratio, 1)
            _remaining = round(hours - _spent, 1)
            _pct = int(_ratio * 100)
        else:
            _spent = 0.0
            _remaining = 0.0
            _pct = 0
        # Demo status_id 對照
        _demo_sid_map = {"New": 1, "In Progress": 2, "On Hold": 3,
                         "Confirmed": 4, "Scheduled": 5, "Closed": 10, "Rejected": 11}
        return {
            "id": wp_id,
            "subject": subject,
            "type": wp_type,
            "status": status,
            "status_id": _demo_sid_map.get(status),
            "is_closed": is_closed,
            "assignee_id": None if unassigned else user["id"],
            "assignee_name": "" if unassigned else user["name"],
            "author_id": user["id"],
            "author_name": user["name"],
            "project_id": proj["id"],
            "project_name": proj["name"],
            "start_date": start,
            "due_date": due,
            "estimated_hours": hours,
            "spent_hours": _spent,
            "remaining_hours": _remaining,
            "percent_done": _pct,
            # ★ v3.4.1: derived 欄位（Demo 模式與自身值相同）
            "derived_estimated_hours": hours,
            "derived_remaining_hours": _remaining,
            "derived_percent_done": _pct,
            "updated_at": updated,
            # 專案完成率（逐年）依專案 createdAt 分組；DEMO 讓 WP 沿用專案建立年份
            "created_at": proj.get("created_at") or str(_TODAY - _d(days=30)),
        }

    # ── 1) 今日到期（4 筆）──────────────────────────────────
    wps.append(_wp("整合測試報告撰寫",         "Task",    "In Progress", 0, 0, 0, -1))
    wps.append(_wp("API 文件更新",             "Task",    "New",         1, 1, 0, -2))
    wps.append(_wp("客戶 UAT 環境部署",        "Task",    "In Progress", 2, 0, 0, 0))
    wps.append(_wp("Sprint Review 簡報準備",   "Task",    "New",         3, 2, 0, -1))

    # ── 2) 逾期未結（6 筆，含 3 筆里程碑）──────────────────
    wps.append(_wp("Phase-2 交付里程碑",        "Milestone", "In Progress", 0, 0, -5,  -6))
    wps.append(_wp("資安稽核里程碑",            "Milestone", "Scheduled",   1, 2, -3,  -4))
    wps.append(_wp("官網上線里程碑",            "Milestone", "In Progress", 2, 1, -8,  -9))
    wps.append(_wp("後端 API 重構",            "Task",    "In Progress", 3, 0, -4,  -5))
    wps.append(_wp("權限模組修復",             "Bug",     "New",         4, 2, -2,  -3))
    wps.append(_wp("第三方套件升級",           "Task",    "On Hold",     0, 0, -7,  -8))

    # ── 3) 滯留任務（5 筆：In Progress + 更新 > 7天前）─────
    wps.append(_wp("資料庫效能優化",           "Task",    "In Progress", 1, 0, 5,  -12))
    wps.append(_wp("報表模組重構",             "Task",    "In Progress", 2, 1, 3,  -15))
    wps.append(_wp("舊版 API 相容層",          "Feature", "In Progress", 3, 0, 7,  -10))
    wps.append(_wp("搜尋功能改善",             "Task",    "In Progress", 4, 1, 10, -20))
    wps.append(_wp("CI/CD Pipeline 調整",      "Task",    "In Progress", 0, 2, 8,  -9))

    # ── 4) 本週到期（5 筆，不含今日）────────────────────────
    wps.append(_wp("前端單元測試補齊",         "Task",    "In Progress", 1, 1, 1, -1))
    wps.append(_wp("系統監控告警設定",         "Task",    "New",         2, 2, 2, -2))
    wps.append(_wp("使用者手冊更新",           "Task",    "In Progress", 3, 0, 3, -1))
    wps.append(_wp("效能壓測報告",             "Task",    "New",         4, 0, 4, -3))
    wps.append(_wp("Sprint 結束里程碑",        "Milestone","Scheduled",  0, 1, 5, -2))

    # ── 5) 未指派任務（4 筆）────────────────────────────────
    wps.append(_wp("新功能需求分析",           "Task",    "New",         0, 0, 6,  -1, unassigned=True))
    wps.append(_wp("Bug#2892 重現確認",        "Bug",     "New",         0, 2, 3,  -2, unassigned=True))
    wps.append(_wp("Q2 資安掃描排程",          "Task",    "New",         0, 2, 10, -1, unassigned=True))
    wps.append(_wp("客戶回饋整理",             "Task",    "Confirmed",   0, 1, 5,  -3, unassigned=True))

    # ── 6) 無工時估算（3 筆，非 Milestone）──────────────────
    wps.append(_wp("UI 設計稿審核",            "Task",    "In Progress", 1, 1, 5,  -1, est_hours=0.0))
    wps.append(_wp("技術債務清理",             "Task",    "New",         3, 0, 8,  -2, est_hours=0.0))
    wps.append(_wp("部門會議記錄整理",         "Task",    "In Progress", 4, 2, 3,  -1, est_hours=0.0))

    # ── 7) 已結案 / Rejected（8 筆，充實完成率）─────────────
    wps.append(_wp("登入頁面改版",             "Task",    "Closed",      0, 1, -10, -3, est_hours=12.0))
    wps.append(_wp("Email 通知模組",           "Feature", "Closed",      1, 0, -8,  -2, est_hours=16.0))
    wps.append(_wp("Docker 映像優化",          "Task",    "Closed",      2, 2, -5,  -1, est_hours=8.0))
    wps.append(_wp("Phase-1 交付里程碑",       "Milestone","Closed",     3, 0, -20, -15))
    wps.append(_wp("多語系支援",               "Feature", "Closed",      4, 1, -12, -4, est_hours=20.0))
    wps.append(_wp("舊資料遷移腳本",           "Task",    "Rejected",    0, 0, -6,  -2, est_hours=6.0))
    wps.append(_wp("冗餘 API 移除",            "Task",    "Closed",      1, 2, -3,  -1, est_hours=4.0))
    wps.append(_wp("壓力測試自動化",           "Task",    "Closed",      2, 0, -7,  -2, est_hours=10.0))

    # ── 8) 一般開放任務（填充至豐富度）──────────────────────
    wps.append(_wp("行動版 RWD 調整",          "Task",    "In Progress", 3, 1, 12, -1))
    wps.append(_wp("SSO 整合開發",             "Feature", "In Progress", 4, 2, 14, -2))
    wps.append(_wp("自動化部署腳本",           "Task",    "New",         0, 0, 9,  -1))
    wps.append(_wp("API Rate Limit 實作",      "Task",    "In Progress", 1, 2, 11, -3))
    wps.append(_wp("Log 集中化方案",           "Task",    "New",         2, 0, 15, -1))
    wps.append(_wp("備份還原演練",             "Task",    "Scheduled",   3, 2, 20, -2))
    wps.append(_wp("新員工入職 checklist",     "Task",    "New",         4, 1, 7,  -1))

    # ── 9) 效益錨點：讓每個專案「最晚 due_date」落在不同月份 ───────
    #    proj_idx: 0=ERP(101) 1=官網(102) 2=資安(103) 3=行動App(104) 4=DW(105)
    #    錨點 due_offset 皆 >30，凌駕上面既有任務（最大約 +20），成為各專案最晚到期日
    wps.append(_wp("ERP 效益結案審查",     "Task",      "In Progress", 0, 0, 35,  -1, est_hours=8.0))
    wps.append(_wp("官網效益回顧",         "Task",      "In Progress", 1, 1, 70,  -2, est_hours=6.0))
    wps.append(_wp("資安效益稽核",         "Task",      "New",         2, 2, 100, -1, est_hours=5.0))

    # ── 10) 專案 104「行動 App 開發」= 全部開放 → 逐年完成率算「進行中」──
    wps.append(_wp("行動 App 需求訪談",    "Task",      "In Progress", 3, 3, 25, -1, est_hours=10.0))
    wps.append(_wp("行動 App 原型設計",    "Task",      "New",         4, 3, 55, -2, est_hours=14.0))
    wps.append(_wp("行動 App 上線里程碑",  "Milestone", "In Progress", 0, 3, 60, -3))

    # ── 11) 專案 105「資料倉儲整併」= 全部結案 → 逐年完成率算「已完成」──
    wps.append(_wp("DW 架構設計",          "Task",      "Closed", 1, 4, -95, -92, est_hours=12.0))
    wps.append(_wp("DW ETL 開發",          "Task",      "Closed", 2, 4, -88, -85, est_hours=20.0))
    wps.append(_wp("DW 整併結案里程碑",    "Milestone", "Closed", 3, 4, -90, -88))

    return wps


# 快取 (模組層級)
_demo_wps_cache = None  # type: Optional[List[Dict[str, Any]]]


def _get_demo_wps() -> List[Dict[str, Any]]:
    global _demo_wps_cache
    if _demo_wps_cache is None:
        _demo_wps_cache = _generate_demo_work_packages()
    return _demo_wps_cache


def _demo_get_all_groups() -> List[Dict[str, Any]]:
    """Demo 模式：回傳模擬群組清單。"""
    return list(_DEMO_GROUPS)


def _demo_get_group_members(group_id: str) -> List[int]:
    """Demo 模式：依 group_id 回傳該部門成員（各部門互異且部分重疊）。

    未指定 group_id 時回傳全部假成員（維持部級單一群組的舊行為）。
    """
    if not group_id:
        return [u["id"] for u in _DEMO_USERS]
    try:
        return list(_DEMO_GROUP_MEMBERS.get(int(group_id), []))
    except (ValueError, TypeError):
        return []


def _demo_get_all_users() -> List[Dict[str, Any]]:
    return list(_DEMO_USERS)


def _demo_get_projects() -> List[Dict[str, Any]]:
    # 保留 created_at / custom_fields，供效益完成率與逐年專案完成率使用
    return [{"id": p["id"], "name": p["name"], "identifier": p.get("identifier", ""),
             "created_at": p.get("created_at", ""),
             "custom_fields": dict(p.get("custom_fields", {}))}
            for p in _DEMO_PROJECTS]


def _demo_get_project_custom_fields() -> List[Dict[str, Any]]:
    return [{"key": "customField1", "label": "產出效益", "type": "Integer"}]


def _demo_get_work_packages(filters: Optional[List[Dict]] = None) -> List[Dict[str, Any]]:
    # Demo 模式忽略 filters，回傳全部
    return _get_demo_wps()


# ---------------------------------------------------------------------------
# 公開介面 — 自動切換 DEMO / 真實
# ---------------------------------------------------------------------------

def get_all_groups() -> List[Dict[str, Any]]:
    """取得所有群組清單 [{"id": 7, "name": "研發部"}, ...]。"""
    if _is_demo_mode():
        return _demo_get_all_groups()
    return _real_get_all_groups()


def get_all_statuses() -> Dict[int, Dict[str, Any]]:
    """取得所有狀態定義 {status_id: {"name": ..., "is_closed": bool}}。"""
    return _load_status_map()


def get_group_members(group_id: str = "") -> List[int]:
    """取得指定 Group 的成員 User ID 清單。"""
    gid = group_id or get_group_id()
    if not gid:
        # 未設定 group_id，Demo 模式回傳全部假成員
        if _is_demo_mode():
            return _demo_get_group_members("")
        return []
    if _is_demo_mode():
        return _demo_get_group_members(gid)
    return _real_get_group_members(gid)


def get_members_for_groups(group_ids: List[str]) -> List[int]:
    """處級：多個部門 Group 的成員 ID 聯集（自動去重、保序）。

    空清單時：DEMO 回傳全部假成員；真實模式回傳空（交由呼叫端顯示提示）。
    """
    if not group_ids:
        return get_group_members("") if _is_demo_mode() else []
    seen = set()  # type: set
    union = []  # type: List[int]
    for gid in group_ids:
        for uid in get_group_members(str(gid)):
            if uid not in seen:
                seen.add(uid)
                union.append(uid)
    return union


def get_project_custom_fields() -> List[Dict[str, Any]]:
    """回傳可用的數值型專案自訂欄位 [{"key","label","type"}]，供設定頁挑選效益欄位。"""
    if _is_demo_mode():
        return _demo_get_project_custom_fields()
    return _real_get_project_custom_fields()


def get_all_users() -> List[Dict[str, Any]]:
    """取得所有使用者列表（已正規化為平面 dict）。"""
    if _is_demo_mode():
        return _demo_get_all_users()
    return _real_get_all_users()


def get_projects() -> List[Dict[str, Any]]:
    """取得所有專案列表。"""
    if _is_demo_mode():
        return _demo_get_projects()
    return _real_get_projects()


def get_work_packages(filters: Optional[List[Dict]] = None) -> List[Dict[str, Any]]:
    """取得工作包列表（已正規化為平面 dict，可帶 OpenProject filter）。"""
    if _is_demo_mode():
        return _demo_get_work_packages(filters)
    return _real_get_work_packages(filters)


def get_work_packages_by_projects(project_ids: List[str]) -> List[Dict[str, Any]]:
    """取得指定專案的所有工作包（含已結案）。

    同時帶 status:* 和 project:= 兩個 filter。
    """
    if not project_ids:
        return get_work_packages()
    if _is_demo_mode():
        all_wps = _demo_get_work_packages()
        pid_set = set()
        for pid in project_ids:
            try:
                pid_set.add(int(pid))
            except (ValueError, TypeError):
                pass
        if not pid_set:
            return all_wps
        return [wp for wp in all_wps if wp.get("project_id") in pid_set]
    # 真實模式：組合 filter
    filters = [
        {"status": {"operator": "*", "values": []}},
        {"project": {"operator": "=", "values": project_ids}},
    ]
    return _real_get_work_packages(filters)


def get_projects_accessible() -> List[Dict[str, Any]]:
    """取得目前 API Key 可存取的所有專案 [{"id": ..., "name": ..., "identifier": ...}]。

    OpenProject API 自動根據登入權限只回傳有權看到的專案。
    """
    if _is_demo_mode():
        return _demo_get_projects()
    try:
        elements = _api_get_all_pages("projects", {"pageSize": 200})
        # 正規化：保留 created_at + custom_fields（效益完成率 / 逐年專案完成率需要）
        return [_normalize_project(p) for p in elements]
    except Exception as e:
        print("[op_api] 無法取得專案清單: {}".format(e), file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# Time Entries（工時打卡） — v3.5.0 新增
# ---------------------------------------------------------------------------
#
# 為什麼需要這個？
#   OpenProject 的工時其實有「兩種視角」：
#   1) WP 層級的 spentTime → 該 task 上「所有人」累計時數
#      （這是 op_api 既有的 spent_hours 欄位）
#   2) Time Entry 層級 → 「每個人」實際打卡的明細
#      （這是 OpenProject 網頁「Time and costs」報表使用的來源）
#
#   過去 dashboard.py 在計算「人均負荷 / 個人已投入」時，用的是 (1)，
#   把整個 task 的累計時數全部歸給 assignee。這在以下情境會嚴重失真：
#     - 共用 task（休假 / 週會 / 教育訓練）：assignee 一個人被算了所有人的時數
#     - 跨人協助：實際打卡人沒被計入
#     - 未指派 task 的時數會直接消失
#
#   v3.5.0 起，dashboard 的「人均負荷 / 個人已投入」改用 (2)，
#   與 OpenProject 網頁的 by-user 報表完全一致。
# ---------------------------------------------------------------------------

def _real_get_time_entries(user_ids=None, project_ids=None,
                           from_date=None, to_date=None):
    # type: (Optional[List[int]], Optional[List[Any]], Optional[str], Optional[str]) -> List[Dict[str, Any]]
    """從 /api/v3/time_entries 撈取所有工時打卡明細。

    Parameters
    ----------
    user_ids   : 限定使用者；空值代表不限。
    project_ids: 限定專案；空值代表不限。
    from_date  : ISO 日期字串 YYYY-MM-DD（含）。
    to_date    : ISO 日期字串 YYYY-MM-DD（含）。

    Returns
    -------
    List of dict:
      {id, user_id, user_name, wp_id, wp_subject, project_id, project_name,
       hours, spent_on, comment, activity_id, activity_name}
    """
    filters = []  # type: List[Dict[str, Any]]
    if user_ids:
        filters.append({"user": {"operator": "=",
                                  "values": [str(u) for u in user_ids if u]}})
    if project_ids:
        filters.append({"project": {"operator": "=",
                                     "values": [str(p) for p in project_ids if p]}})
    if from_date and to_date:
        filters.append({"spentOn": {"operator": "<>d",
                                     "values": [from_date, to_date]}})

    params = {"pageSize": 500}  # type: Dict[str, Any]
    if filters:
        params["filters"] = _json.dumps(filters)

    try:
        elements = _api_get_all_pages("time_entries", params)
    except Exception as e:
        print("[op_api] 無法取得 time_entries: {}".format(e), file=sys.stderr)
        return []

    results = []  # type: List[Dict[str, Any]]
    for e in elements:
        links = e.get("_links", {}) or {}
        uid = _href_id(links, "user")
        wid = _href_id(links, "workPackage")
        pid = _href_id(links, "project")
        aid = _href_id(links, "activity")
        hours_raw = e.get("hours") or 0
        hours = _parse_iso_duration_hours(hours_raw)
        spent_on = str(e.get("spentOn") or "")
        if spent_on and "T" in spent_on:
            spent_on = spent_on.split("T")[0]
        comment_obj = e.get("comment") or {}
        if isinstance(comment_obj, dict):
            comment_text = comment_obj.get("raw", "") or ""
        else:
            comment_text = str(comment_obj or "")
        results.append({
            "id": e.get("id"),
            "user_id": uid,
            "user_name": _href_title(links, "user"),
            "wp_id": wid,
            "wp_subject": _href_title(links, "workPackage"),
            "project_id": pid,
            "project_name": _href_title(links, "project"),
            "hours": hours,
            "spent_on": spent_on,
            "comment": _sanitize_surrogates(comment_text),
            "activity_id": aid,
            "activity_name": _href_title(links, "activity"),
        })

    print("[op_api] 取得 {} 筆 time_entries (users={}, projects={}, range={}~{})"
          .format(len(results),
                  len(user_ids) if user_ids else "all",
                  len(project_ids) if project_ids else "all",
                  from_date or "-", to_date or "-"),
          file=sys.stderr)
    return results


def _demo_get_time_entries(user_ids=None, project_ids=None,
                           from_date=None, to_date=None):
    # type: (Optional[List[int]], Optional[List[Any]], Optional[str], Optional[str]) -> List[Dict[str, Any]]
    """Demo 模式：從假 WP 衍生 time_entries，方便離線展示。"""
    today = datetime.date.today()
    user_set = set(user_ids) if user_ids else None
    proj_set = set()
    if project_ids:
        for p in project_ids:
            try:
                proj_set.add(int(p))
            except (ValueError, TypeError):
                pass
    entries = []
    for wp in _get_demo_wps():
        if (wp.get("spent_hours") or 0) <= 0:
            continue
        if user_set is not None and wp.get("assignee_id") not in user_set:
            continue
        if proj_set and wp.get("project_id") not in proj_set:
            continue
        spent_on = wp.get("updated_at") or str(today)
        entries.append({
            "id": "demo-te-{}".format(wp.get("id")),
            "user_id": wp.get("assignee_id"),
            "user_name": wp.get("assignee_name", ""),
            "wp_id": wp.get("id"),
            "wp_subject": wp.get("subject", ""),
            "project_id": wp.get("project_id"),
            "project_name": wp.get("project_name", ""),
            "hours": float(wp.get("spent_hours") or 0),
            "spent_on": spent_on,
            "comment": "(demo) 衍生自 WP spentTime",
            "activity_id": None,
            "activity_name": "",
        })
    return entries


def get_time_entries(user_ids=None, project_ids=None,
                     from_date=None, to_date=None):
    # type: (Optional[List[int]], Optional[List[Any]], Optional[str], Optional[str]) -> List[Dict[str, Any]]
    """取得工時打卡明細（自動切換 DEMO / 真實）。

    ★ 這是 v3.5.0 新增、用來修復「人均負荷時數與網頁不一致」的關鍵 API。
    ★ 真實模式需要 API Key 具有 "View time entries" 權限。
    """
    if _is_demo_mode():
        return _demo_get_time_entries(user_ids, project_ids, from_date, to_date)
    return _real_get_time_entries(user_ids, project_ids, from_date, to_date)
