# -*- coding: utf-8 -*-
"""
dashboard.py — 高階治理報表（各處 / 各部 · 年 / 月 / 週）
相容 Python 3.8.10+，純標準庫，零第三方套件。

設計目標（依大老闆需求）：
  1. 專案如期完成狀態（量體 + 比率），未完成需有說明
  2. 時程任何更動要有紀錄與說明（誰 commit、依據哪些資訊）——來自 OpenProject 活動紀錄(journal)
  3. 新增專案要有紀錄與說明
  4. 效益如期完成狀態（量體 + 比率），未達標需有說明
  5. 效益任何更動要有紀錄與說明

★ 佐證原則：報表中每一個專案 / 任務 / 異動事件都可點擊連回 OpenProject 原始頁面。
★ 資料一律取自既有連線設定（config.json，與處級儀表板同一台 OpenProject）。

啟動：python run_dashboard.py  → http://localhost:8504
"""

import os
import sys
import re
import html
import json
import datetime
import threading
import webbrowser
import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config_mgr
import op_api

VERSION = "0.2.0-proto"
SERVER_PORT = 8504
TODAY = datetime.date.today()
_CACHE_TTL = 300           # 模型快取秒數
MAX_ACTIVITY_FETCH = 120   # 單次最多抓取幾個專案的 anchor 活動紀錄（保護連線）
ACTIVITY_WORKERS = 24      # 平行抓取活動紀錄的執行緒數（加速首次載入）

# 日期關鍵字（判斷 journal 中的「完成日 / 到期日」欄位變更）——多語系
_DATE_FIELD_HINTS = [
    "finish date", "due date", "end date", "date",
    "完成日", "結束日", "到期", "截止", "期限",
]
_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")

# 「暫停中」狀態關鍵字（客戶 Pending / 插單等導致任務暫停待命）——多語系
_PAUSED_STATUS_HINTS = [
    "暫停", "暫緩", "保留", "擱置", "停擺", "待客戶", "待料", "卡關",
    "on hold", "hold", "pending", "paused", "stalled", "blocked",
]


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def esc(s):
    return html.escape(str(s if s is not None else ""))


def _is_paused_status(status_name):
    """任務狀態是否屬於『暫停中』（客戶 Pending / 插單等待命）。"""
    if not status_name:
        return False
    low = str(status_name).lower()
    return any(k in low for k in _PAUSED_STATUS_HINTS)


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def fmt_num(v):
    try:
        f = float(v)
    except (ValueError, TypeError):
        return "0"
    if abs(f - round(f)) < 1e-9:
        return "{:,}".format(int(round(f)))
    return "{:,.1f}".format(f)


def pct(n, d):
    return (n / d * 100.0) if d else 0.0


def base_url():
    return (config_mgr.get_base_url() or "").rstrip("/")


def wp_url(wp_id):
    return "{}/work_packages/{}".format(base_url(), wp_id)


def proj_url(proj):
    ident = proj.get("identifier") or proj.get("id")
    return "{}/projects/{}".format(base_url(), ident)


def proj_wp_url(proj):
    """專案的工作項目清單：僅開放（進行中 / 未結）狀態、依到期日排序（逾期在前）。"""
    ident = proj.get("identifier") or proj.get("id")
    from urllib.parse import quote
    props = ('{"c":["id","type","subject","status","assignee","startDate","dueDate",'
             '"percentageDone"],"t":"dueDate:asc","f":[{"n":"status","o":"o","v":[]}]}')
    return "{}/projects/{}/work_packages?query_props={}".format(base_url(), ident, quote(props))


def proj_activity_url(proj):
    """專案總體活動 / 說明頁（所有留言與異動）。"""
    ident = proj.get("identifier") or proj.get("id")
    return "{}/projects/{}/activity".format(base_url(), ident)


def period_window(mode):
    """回傳 (start, end, label)；mode ∈ year|month|week。"""
    if mode == "year":
        s = datetime.date(TODAY.year, 1, 1)
        e = datetime.date(TODAY.year, 12, 31)
        return s, e, "{} 年".format(TODAY.year)
    if mode == "month":
        s = datetime.date(TODAY.year, TODAY.month, 1)
        if TODAY.month == 12:
            e = datetime.date(TODAY.year, 12, 31)
        else:
            e = datetime.date(TODAY.year, TODAY.month + 1, 1) - datetime.timedelta(days=1)
        return s, e, "{}-{:02d} 月".format(TODAY.year, TODAY.month)
    # week（ISO 週：週一~週日）
    s = TODAY - datetime.timedelta(days=TODAY.weekday())
    e = s + datetime.timedelta(days=6)
    iso = TODAY.isocalendar()
    return s, e, "{} 年 第 {} 週（{}~{}）".format(iso[0], iso[1], s.isoformat(), e.isoformat())


def _in(d, s, e):
    return bool(d) and s <= d <= e


# ---------------------------------------------------------------------------
# 資料模型建立（一次抓取，快取）
# ---------------------------------------------------------------------------

_model_cache = {"ts": None, "data": None, "err": None}


def _get_team_tasks(all_wps, member_ids):
    id_set = set(member_ids)
    team_projects = set()
    for wp in all_wps:
        if wp.get("assignee_id") in id_set:
            team_projects.add(wp.get("project_id"))
    return [wp for wp in all_wps
            if wp.get("assignee_id") in id_set
            or (not wp.get("assignee_id") and wp.get("project_id") in team_projects)]


def _pick_anchor(wps):
    """挑選代表任務（anchor）與其到期日。

    規則（避免用已完成的舊任務誤判逾期）：
      1. 優先在「未關閉」任務中取到期日最晚者 → 作為目前目標完成日。
      2. 未關閉任務皆無到期日時，退回用「已關閉」任務中到期日最晚者，
         並回傳 no_target_due=True（代表未完成工作尚無明確目標完成日）。
    回傳 (anchor, anchor_due, no_target_due)。
    """
    open_best = open_due = None
    closed_best = closed_due = None
    for w in wps:
        d = _parse_date(w.get("due_date"))
        if not d:
            continue
        if w.get("is_closed"):
            if closed_due is None or d > closed_due:
                closed_due, closed_best = d, w
        else:
            if open_due is None or d > open_due:
                open_due, open_best = d, w
    if open_best is not None:
        return open_best, open_due, False
    if closed_best is not None:
        return closed_best, closed_due, True
    return None, None, True


def _parse_schedule_changes(activities):
    """從 anchor 任務的活動紀錄解析『完成/到期日』變更事件。

    回傳 [{"old","new","user","at","comment"}...]，依時間排序。
    """
    events = []
    for act in activities:
        details = (act.get("details") or "")
        segs = [s.strip() for s in details.split("|") if s.strip()]
        for seg in segs:
            low = seg.lower()
            if not any(h in low for h in _DATE_FIELD_HINTS):
                continue
            dates = _DATE_RE.findall(seg)
            if not dates:
                continue
            norm = ["{:04d}-{:02d}-{:02d}".format(int(a), int(b), int(c)) for a, b, c in dates]
            old = norm[0] if len(norm) >= 2 else ""
            new = norm[-1]
            events.append({
                "old": old, "new": new,
                "user": act.get("user_name") or "（系統）",
                "at": (act.get("created_at") or "")[:10],
                "comment": act.get("comment") or "",
            })
    events.sort(key=lambda x: x["at"])
    return events


def _latest_comment(activities):
    txt = ""
    at = ""
    for act in activities:
        c = (act.get("comment") or "").strip()
        if c:
            if (act.get("created_at") or "") >= at:
                at, txt = act.get("created_at") or "", c
    return txt


def _benefit_notes(activities, benefit_field_id):
    """效益相關留言 / 欄位變更（供佐證）。"""
    notes = []
    key = (benefit_field_id or "").lower()
    for act in activities:
        blob = ((act.get("comment") or "") + " " + (act.get("details") or ""))
        low = blob.lower()
        if "效益" in blob or (key and key in low) or "benefit" in low:
            notes.append({
                "user": act.get("user_name") or "（系統）",
                "at": (act.get("created_at") or "")[:10],
                "text": (act.get("comment") or act.get("details") or "").strip(),
            })
    return notes


def _scan_keyword_notes(activities, keywords):
    """掃描活動紀錄中含指定關鍵字的留言 / 欄位變更，回傳佐證清單。"""
    hits = []
    kws = [k.lower() for k in (keywords or [])]
    if not kws:
        return hits
    for act in activities:
        blob = ((act.get("comment") or "") + " " + (act.get("details") or ""))
        low = blob.lower()
        if any(k in low for k in kws):
            hits.append({
                "user": act.get("user_name") or "（系統）",
                "at": (act.get("created_at") or "")[:10],
                "text": (act.get("comment") or act.get("details") or "").strip(),
            })
    hits.sort(key=lambda x: x["at"])
    return hits


def _detect_approval(activities, keywords):
    """依審批關鍵字判斷新增專案的審批狀態；取最新一筆為準。

    OpenProject 目前無審批欄位 → 以 journal 關鍵字暫代；
    找不到關鍵字則視為『待審批』。
    """
    hits = _scan_keyword_notes(activities, keywords)
    if hits:
        h = hits[-1]
        return {"status": "已審批", "user": h["user"], "at": h["at"], "note": h["text"]}
    return {"status": "待審批", "user": "", "at": "", "note": ""}


def build_model(force=False):
    """建立報表資料模型。回傳 dict：{projects:[...], meta:{...}, err:str|None}。"""
    now = datetime.datetime.now()
    if (not force and _model_cache["data"] is not None and _model_cache["ts"]
            and (now - _model_cache["ts"]).total_seconds() < _CACHE_TTL):
        return _model_cache["data"]

    err = None
    projects_out = []
    meta = {"demo": op_api._is_demo_mode(), "generated": now.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        benefit_field_id = config_mgr.get_benefit_field_id()
        dept_field_id = config_mgr.get_dept_field_id()
        manpower_field_id = config_mgr.get_manpower_field_id()
        eproject_field_id = config_mgr.get_eproject_field_id()
        category_field_id = config_mgr.get_category_field_id()
        dept_to_div = config_mgr.get_dept_to_division()
        div_to_center = config_mgr.get_division_to_center()
        remediation_kw = config_mgr.get_remediation_keywords()
        approval_kw = config_mgr.get_approval_keywords()

        member_ids = op_api.get_members_for_groups(config_mgr.get_group_ids())
        all_wps = op_api.get_work_packages()
        team_wps = _get_team_tasks(all_wps, member_ids)
        projects = op_api.get_projects()
        proj_by_id = {p.get("id"): p for p in projects}

        # 排除「已中止 / 已終止」等狀態的專案（避免資料庫大量已終止專案污染數據）
        excl_status = set(config_mgr.get_excluded_project_statuses())
        excluded_pids = {p.get("id") for p in projects
                         if (p.get("status_code") in excl_status) or (p.get("status") in excl_status)}
        meta["excluded_terminated"] = len(excluded_pids)

        # 依專案分組 team 任務（跳過已排除狀態的專案）
        grouped = {}
        for wp in team_wps:
            pid = wp.get("project_id")
            if pid in excluded_pids:
                continue
            grouped.setdefault(pid, []).append(wp)

        # ── 第一階段：組裝各專案基礎資料 + 選出 anchor ─────────────
        recs = []
        for pid, wps in grouped.items():
            proj = proj_by_id.get(pid, {"id": pid, "name": "專案#{}".format(pid),
                                        "identifier": "", "custom_fields": {}})
            total = len(wps)
            closed = sum(1 for w in wps if w.get("is_closed"))
            completion = (closed / total) if total else 0.0
            done = bool(total) and closed == total
            anchor, anchor_due, no_target_due = _pick_anchor(wps)
            comp_date = None  # 完成日近似：已結案任務中最晚 updated_at
            for w in wps:
                if w.get("is_closed"):
                    u = _parse_date(w.get("updated_at"))
                    if u and (comp_date is None or u > comp_date):
                        comp_date = u
            # 暫停中：尚未結案且狀態屬「暫停 / Pending / On Hold」的任務
            paused_wps = [w for w in wps
                          if not w.get("is_closed") and _is_paused_status(w.get("status"))]
            recs.append({
                "pid": pid, "proj": proj, "total": total, "closed": closed,
                "completion": completion, "done": done,
                "anchor": anchor, "anchor_due": anchor_due, "comp_date": comp_date,
                "no_target_due": no_target_due,
                "paused_wps": paused_wps,
            })

        # ── 第二階段：平行抓取 anchor 活動紀錄（原為序列 ~120 次 HTTP，是主要瓶頸）──
        anchors = [(i, r["anchor"].get("id")) for i, r in enumerate(recs)
                   if r["anchor"]][:MAX_ACTIVITY_FETCH]
        acts_by_idx = {}
        if anchors:
            def _fetch(item):
                idx, aid = item
                try:
                    return idx, op_api.get_wp_activities(aid)
                except Exception as e:  # noqa
                    print("[report] anchor#{} activities 失敗: {}".format(aid, e), file=sys.stderr)
                    return idx, []
            with concurrent.futures.ThreadPoolExecutor(max_workers=ACTIVITY_WORKERS) as ex:
                for idx, acts in ex.map(_fetch, anchors):
                    acts_by_idx[idx] = acts

        # ── 第三階段：計算衍生欄位並組裝輸出 ───────────────────────
        for i, r in enumerate(recs):
            proj = r["proj"]
            pid = r["pid"]
            total, closed = r["total"], r["closed"]
            completion, done = r["completion"], r["done"]
            anchor, anchor_due, comp_date = r["anchor"], r["anchor_due"], r["comp_date"]
            # 未完成工作尚無明確目標完成日（anchor 退回用已完成舊任務日期）
            no_target = bool(r.get("no_target_due")) and not done

            acts = acts_by_idx.get(i, [])
            if acts:
                sched_events = _parse_schedule_changes(acts)
                latest_note = _latest_comment(acts)
                ben_notes = _benefit_notes(acts, benefit_field_id)
                remediation_hits = _scan_keyword_notes(acts, remediation_kw)
                approval = _detect_approval(acts, approval_kw)
            else:
                sched_events, latest_note, ben_notes, remediation_hits = [], "", [], []
                approval = {"status": "待審批", "user": "", "at": "", "note": ""}

            baseline_due = None
            if sched_events:
                first = sched_events[0]
                baseline_due = _parse_date(first["old"]) or _parse_date(first["new"])
            if baseline_due is None:
                baseline_due = anchor_due

            # 未設目標完成日時不以舊任務日期誤判逾期
            overdue_open = bool(anchor_due and anchor_due < TODAY and not done and not no_target)
            on_time_cur = bool(done and comp_date and anchor_due and comp_date <= anchor_due)
            on_time_base = bool(done and comp_date and baseline_due and comp_date <= baseline_due)
            benefit = op_api.get_project_benefit(proj, benefit_field_id) if benefit_field_id else 0.0
            realized = benefit if done else benefit * completion
            cf = proj.get("custom_fields") or {}
            manpower = op_api.get_project_benefit(proj, manpower_field_id) if manpower_field_id else 0.0
            _ev = cf.get(eproject_field_id)
            eproject = (_ev is True) or (str(_ev).strip().lower() in ("true", "1", "yes", "是"))
            category = str(cf.get(category_field_id) or "").strip()
            dept = (proj.get("custom_fields") or {}).get(dept_field_id) or "（未標部門）"
            division = dept_to_div.get(dept) or dept  # 未對照時暫以部門名代處別
            center = div_to_center.get(division) or division  # 未對照時暫以處名代中心
            remediation = "；".join(h["text"] for h in remediation_hits if h["text"])

            projects_out.append({
                "id": proj.get("id"), "name": proj.get("name") or "專案#{}".format(pid),
                "identifier": proj.get("identifier", ""), "url": proj_url(proj),
                "wp_list_url": proj_wp_url(proj), "activity_url": proj_activity_url(proj),
                "dept": dept, "division": division, "center": center,
                "created": _parse_date(proj.get("created_at")),
                "total": total, "closed": closed, "completion": completion, "done": done,
                "anchor_id": anchor.get("id") if anchor else None,
                "anchor_subject": anchor.get("subject") if anchor else "",
                "anchor_url": wp_url(anchor.get("id")) if anchor else "",
                "anchor_due": anchor_due, "baseline_due": baseline_due,
                "comp_date": comp_date,
                "overdue_open": overdue_open, "no_target_due": no_target,
                "on_time_cur": on_time_cur, "on_time_base": on_time_base,
                "paused": bool(r["paused_wps"]), "paused_cnt": len(r["paused_wps"]),
                "paused_tasks": [{"subject": w.get("subject") or "任務",
                                  "status": w.get("status") or "",
                                  "url": wp_url(w.get("id"))} for w in r["paused_wps"]],
                "sched_events": sched_events, "latest_note": latest_note,
                "remediation": remediation, "approval": approval,
                "benefit": benefit, "realized": realized, "benefit_notes": ben_notes,
                "manpower": manpower, "eproject": eproject, "category": category,
            })
    except Exception as e:  # noqa
        err = "{}: {}".format(type(e).__name__, e)
        print("[report] build_model 失敗: {}".format(err), file=sys.stderr)

    data = {"projects": projects_out, "meta": meta, "err": err}
    _model_cache.update(ts=now, data=data, err=err)
    return data


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def _iso(d):
    return d.isoformat() if d else None


def _model_to_payload(model):
    """將 build_model() 輸出序列化為前端（Governance Report 設計稿）消費的 JSON 結構。

    欄位命名對齊 report_data.js 的 PROJECTS，讓設計稿的計算 / 渲染邏輯可原封不動移植。
    """
    out = []
    for p in model["projects"]:
        paused = None
        if p.get("paused"):
            paused = {
                "cnt": p.get("paused_cnt", 0),
                "tasks": [{"subject": t.get("subject", "")} for t in p.get("paused_tasks", [])],
            }
        ap = p.get("approval") or {}
        out.append({
            "id": p.get("id"),
            "name": p.get("name") or "",
            "ident": p.get("identifier") or "",
            "center": p.get("center") or "", "division": p.get("division") or "",
            "dept": p.get("dept") or "",
            "total": p.get("total", 0), "closed": p.get("closed", 0),
            "done": bool(p.get("done")),
            "baselineDue": _iso(p.get("baseline_due")),
            "currentDue": _iso(p.get("anchor_due")),
            "compDate": _iso(p.get("comp_date")),
            "noTargetDue": bool(p.get("no_target_due")),
            "onTimeCur": bool(p.get("on_time_cur")),
            "paused": paused,
            "latestNote": p.get("latest_note") or "",
            "remediation": p.get("remediation") or "",
            "benefit": float(p.get("benefit") or 0),
            "manpower": float(p.get("manpower") or 0),
            "eproject": bool(p.get("eproject")),
            "category": p.get("category") or "",
            "created": _iso(p.get("created")) or "",
            "schedEvents": [{
                "old": ev.get("old", ""), "new": ev.get("new", ""),
                "user": ev.get("user", ""), "at": ev.get("at", ""),
                "comment": ev.get("comment", ""),
            } for ev in p.get("sched_events", [])],
            "approval": {
                "status": ap.get("status", "待審批"), "user": ap.get("user", ""),
                "at": ap.get("at", ""), "note": ap.get("note", ""),
            },
            "benefitNotes": [{
                "user": n.get("user", ""), "at": n.get("at", ""), "text": n.get("text", ""),
            } for n in p.get("benefit_notes", [])],
            "wpUrl": p.get("wp_list_url", ""), "projUrl": p.get("url", ""),
            "actUrl": p.get("activity_url", ""),
        })

    targets = config_mgr.get_benefit_targets().get(str(TODAY.year), {})
    bt = [float(targets.get(str(m), 0) or 0) for m in range(1, 13)]
    meta = model.get("meta") or {}
    return {
        "projects": out,
        "benefitTargets": bt,
        "baseUrl": base_url(),
        "today": [TODAY.year, TODAY.month, TODAY.day],
        "generated": meta.get("generated", ""),
        "version": VERSION,
        "demo": bool(meta.get("demo")),
        "err": model.get("err") or "",
    }


def render_page():
    model = build_model()
    payload = _model_to_payload(model)
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return _HTML.replace("/*__DATA__*/null", blob)


_HTML = r"""<!doctype html>
<html lang="zh-Hant"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>高階治理報表 · 中心 / 處 / 部</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Noto+Sans+TC:wght@400;500;700&display=swap" rel="stylesheet">
<style>
    :root {
      --bg: #f6f7f9;
      --panel: #ffffff;
      --panel-soft: #fbfcfd;
      --text: #111827;
      --muted: #6b7280;
      --faint: #9ca3af;
      --line: #e6e8ec;
      --line-strong: #d7dbe2;
      --blue: #2563eb;
      --cyan: #0891b2;
      --green: #0f9f6e;
      --amber: #b7791f;
      --red: #dc2626;
      --purple: #7c3aed;
      --shadow: 0 18px 46px rgba(15, 23, 42, 0.07);
      --soft-shadow: 0 8px 24px rgba(15, 23, 42, 0.05);
      --radius: 8px;
      --sidebar: 248px;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      min-width: 1180px;
      color: var(--text);
      background:
        linear-gradient(180deg, #ffffff 0, #f7f8fa 360px, var(--bg) 760px);
      letter-spacing: 0;
    }

    .shell {
      display: grid;
      grid-template-columns: var(--sidebar) minmax(0, 1fr);
      min-height: 100vh;
    }

    .sidebar {
      position: sticky;
      top: 0;
      height: 100vh;
      border-right: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.82);
      backdrop-filter: blur(18px);
      padding: 24px 18px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 11px;
      padding: 0 8px 24px;
      border-bottom: 1px solid var(--line);
    }

    .mark {
      width: 32px;
      height: 32px;
      border-radius: 8px;
      background:
        linear-gradient(135deg, #111827 0 48%, #2563eb 48% 72%, #0f9f6e 72%);
      box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.18);
    }

    .brand strong {
      display: block;
      font-size: 14px;
      line-height: 1.1;
    }

    .brand span {
      display: block;
      margin-top: 3px;
      color: var(--muted);
      font-size: 12px;
    }

    .nav {
      padding: 18px 4px;
    }

    .nav a {
      display: flex;
      align-items: center;
      gap: 10px;
      min-height: 36px;
      padding: 8px 10px;
      color: #4b5563;
      text-decoration: none;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 560;
    }

    .nav a.active {
      color: #111827;
      background: #f1f4f8;
    }

    .nav .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #c3cad5;
    }

    .nav a.active .dot {
      background: var(--blue);
    }

    .main {
      min-width: 0;
    }

    .topbar {
      position: sticky;
      top: 0;
      z-index: 5;
      display: flex;
      align-items: center;
      justify-content: space-between;
      min-height: 72px;
      padding: 0 40px;
      border-bottom: 1px solid rgba(230, 232, 236, 0.82);
      background: rgba(255, 255, 255, 0.78);
      backdrop-filter: blur(18px);
    }

    .search {
      display: flex;
      align-items: center;
      width: 360px;
      height: 38px;
      padding: 0 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      color: var(--faint);
      font-size: 13px;
    }

    .toolbar {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .icon-button,
    .primary-button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      height: 36px;
      border-radius: 8px;
      border: 1px solid var(--line-strong);
      background: #fff;
      color: #374151;
      font-size: 13px;
      font-weight: 650;
      cursor: default;
    }

    .icon-button {
      width: 36px;
      font-size: 15px;
    }

    .primary-button {
      padding: 0 14px;
      color: #fff;
      border-color: #111827;
      background: #111827;
    }

    .content {
      max-width: 1192px;
      margin: 0 auto;
      padding: 34px 32px 60px;
    }

    .hero {
      display: grid;
      grid-template-columns: minmax(0, 1fr) 320px;
      gap: 32px;
      align-items: end;
      margin-bottom: 26px;
    }

    .eyebrow {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 0 0 10px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
    }

    .pulse {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 0 4px rgba(15, 159, 110, 0.13);
    }

    h1 {
      margin: 0;
      max-width: 820px;
      font-size: 34px;
      line-height: 1.12;
      font-weight: 760;
      letter-spacing: 0;
    }

    .hero p {
      margin: 14px 0 0;
      max-width: 690px;
      color: var(--muted);
      font-size: 15px;
      line-height: 1.65;
    }

    .health-strip {
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: #fff;
      padding: 16px;
      box-shadow: var(--soft-shadow);
    }

    .health-strip .score-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 14px;
    }

    .health-strip strong {
      font-size: 13px;
    }

    .score {
      font-size: 28px;
      font-weight: 780;
    }

    .meter {
      overflow: hidden;
      height: 8px;
      border-radius: 999px;
      background: #eef1f5;
    }

    .meter span {
      display: block;
      height: 100%;
      border-radius: inherit;
      background: linear-gradient(90deg, var(--green), var(--cyan), var(--blue));
    }

    .health-meta {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-top: 14px;
    }

    .health-meta div {
      padding: 9px;
      border-radius: 8px;
      background: #f6f8fb;
    }

    .health-meta b {
      display: block;
      font-size: 13px;
    }

    .health-meta span {
      color: var(--muted);
      font-size: 11px;
    }

    .section {
      margin-top: 28px;
      scroll-margin-top: 92px;
    }

    .section-head {
      display: flex;
      align-items: end;
      justify-content: space-between;
      margin-bottom: 14px;
    }

    .section-head h2 {
      margin: 0;
      font-size: 18px;
      font-weight: 760;
      letter-spacing: 0;
    }

    .section-head p {
      margin: 5px 0 0;
      color: var(--muted);
      font-size: 13px;
    }

    .segmented {
      display: inline-flex;
      gap: 2px;
      padding: 3px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
    }

    .segmented span {
      padding: 6px 10px;
      border-radius: 7px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 650;
      cursor: pointer;
      user-select: none;
    }

    .segmented span.active {
      color: var(--text);
      background: #f1f4f8;
    }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
    }

    .kpi-card,
    .panel,
    .attention-card,
    .activity-list {
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: var(--panel);
      box-shadow: var(--soft-shadow);
    }

    .kpi-card {
      min-height: 150px;
      padding: 18px;
    }

    .kpi-label {
      display: flex;
      justify-content: space-between;
      align-items: center;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }

    .status-dot {
      width: 9px;
      height: 9px;
      border-radius: 999px;
      background: var(--green);
    }

    .status-dot.warn {
      background: var(--amber);
    }

    .status-dot.bad {
      background: var(--red);
    }

    .kpi-value {
      margin-top: 20px;
      font-size: 33px;
      line-height: 1;
      font-weight: 790;
    }

    .kpi-note {
      margin-top: 12px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.45;
    }

    .mini-bars {
      display: flex;
      align-items: end;
      gap: 4px;
      height: 28px;
      margin-top: 16px;
    }

    .mini-bars span {
      flex: 1;
      min-width: 6px;
      border-radius: 999px 999px 3px 3px;
      background: #d8dee8;
    }

    .mini-bars span:nth-child(3),
    .mini-bars span:nth-child(4),
    .mini-bars span:nth-child(5) {
      background: #111827;
    }

    .portfolio-panel {
      position: relative;
      isolation: isolate;
      padding: 0;
      overflow-x: auto;
      overflow-y: hidden;
      box-shadow: var(--shadow);
    }

    table {
      width: 100%;
      min-width: 1420px;
      table-layout: fixed;
      border-collapse: collapse;
    }

    th {
      height: 46px;
      padding: 0 12px;
      color: #6b7280;
      background: #fafbfc;
      border-bottom: 1px solid var(--line);
      font-size: 11px;
      text-align: left;
      text-transform: uppercase;
      font-weight: 760;
    }

    td {
      height: 72px;
      padding: 0 12px;
      border-bottom: 1px solid var(--line);
      font-size: 13px;
      vertical-align: middle;
      overflow-wrap: anywhere;
    }

    tr:last-child td {
      border-bottom: 0;
    }

    th:first-child,
    td:first-child {
      position: sticky;
      left: 0;
      z-index: 4;
      background: #fff;
      box-shadow: 1px 0 0 var(--line), 14px 0 24px -22px rgba(15, 23, 42, 0.5);
    }

    th:first-child {
      z-index: 5;
      background: #fafbfc;
    }

    th:first-child::after,
    td:first-child::after {
      content: "";
      position: absolute;
      top: 0;
      right: -18px;
      width: 18px;
      height: 100%;
      pointer-events: none;
      background: linear-gradient(90deg, #fff 0%, rgba(255, 255, 255, 0));
    }

    th:first-child::after {
      background: linear-gradient(90deg, #fafbfc 0%, rgba(250, 251, 252, 0));
    }

    .project-cell {
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
    }

    .project-logo {
      display: grid;
      place-items: center;
      width: 34px;
      height: 34px;
      border-radius: 8px;
      color: #fff;
      background: #111827;
      font-size: 12px;
      font-weight: 760;
    }

    .project-cell strong,
    .owner strong {
      display: block;
      font-size: 13px;
    }

    .project-cell span,
    .owner span {
      display: block;
      margin-top: 3px;
      color: var(--muted);
      font-size: 12px;
    }

    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 24px;
      padding: 0 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 720;
      white-space: nowrap;
    }

    .pill.green {
      color: #08724f;
      background: #e8f7f1;
    }

    .pill.amber {
      color: #8a5a12;
      background: #fbf0d7;
    }

    .pill.red {
      color: #b91c1c;
      background: #fee8e8;
    }

    .pill.blue {
      color: #1d4ed8;
      background: #e8f0ff;
    }

    .progress-cell {
      min-width: 120px;
    }

    .progress-top {
      display: flex;
      justify-content: space-between;
      margin-bottom: 7px;
      color: var(--muted);
      font-size: 12px;
    }

    .progress {
      overflow: hidden;
      height: 7px;
      border-radius: 999px;
      background: #eef1f5;
    }

    .progress span {
      display: block;
      height: 100%;
      border-radius: inherit;
      background: #111827;
    }

    .benefit {
      font-weight: 760;
    }

    .benefit.good {
      color: var(--green);
    }

    .benefit.mid {
      color: var(--amber);
    }

    .benefit.low {
      color: var(--red);
    }

    .money {
      display: block;
      color: #111827;
      font-weight: 760;
      white-space: nowrap;
    }

    .money-note {
      display: block;
      margin-top: 3px;
      color: var(--muted);
      font-size: 11px;
      white-space: nowrap;
    }

    .continue-score {
      display: inline-flex;
      flex-direction: column;
      justify-content: center;
      min-width: 76px;
      min-height: 42px;
      padding: 6px 9px;
      border-radius: 8px;
      border: 1px solid var(--line);
      background: #f8fafc;
    }

    .continue-score strong {
      font-size: 16px;
      line-height: 1;
    }

    .continue-score span {
      margin-top: 5px;
      color: var(--muted);
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }

    .continue-score.good {
      color: #08724f;
      border-color: #bfe8d7;
      background: #edf9f4;
    }

    .continue-score.warn {
      color: #8a5a12;
      border-color: #f0d397;
      background: #fff8e8;
    }

    .continue-score.bad {
      color: #b91c1c;
      border-color: #f7c4c4;
      background: #fff0f0;
    }

    .attention-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 14px;
    }

    .attention-card {
      min-height: 196px;
      padding: 16px;
      position: relative;
      overflow: hidden;
    }

    .attention-card::before {
      content: "";
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 3px;
      background: var(--red);
    }

    .attention-card.delayed::before {
      background: var(--amber);
    }

    .attention-card.low::before {
      background: var(--purple);
    }

    .attention-card.blocked::before {
      background: var(--red);
    }

    .attention-card h3 {
      margin: 16px 0 4px;
      font-size: 15px;
    }

    .attention-card p {
      margin: 0;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.55;
    }

    .attention-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-top: 14px;
    }

    .reason {
      margin-top: 15px;
      padding-top: 14px;
      border-top: 1px solid var(--line);
      color: #374151;
      font-size: 12px;
      line-height: 1.5;
    }

    .panel {
      padding: 18px;
    }

    .panel.portfolio-panel {
      padding: 0;
    }

    .quality-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 12px;
    }

    .quality-tile {
      padding: 14px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfd;
    }

    .quality-tile span {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }

    .quality-tile strong {
      display: block;
      margin-top: 12px;
      font-size: 26px;
    }

    .sparkline {
      display: flex;
      align-items: end;
      gap: 5px;
      height: 38px;
      margin-top: 13px;
    }

    .sparkline i {
      flex: 1;
      min-width: 8px;
      border-radius: 999px 999px 3px 3px;
      background: #d9dee7;
    }

    .sparkline i:nth-child(n+5) {
      background: #111827;
    }

    .timeline-panel {
      padding: 0;
      overflow: hidden;
    }

    .timeline-summary {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 16px 18px;
      border-bottom: 1px solid var(--line);
      background: #fbfcfd;
    }

    .timeline-summary strong {
      display: block;
      font-size: 13px;
    }

    .timeline-summary span {
      color: var(--muted);
      font-size: 12px;
    }

    .timeline-legend {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }

    .timeline-grid {
      display: grid;
      grid-template-columns: 210px repeat(6, 1fr) 86px;
      position: relative;
    }

    .time-head,
    .project-name,
    .project-date {
      padding: 12px 14px;
      border-bottom: 1px solid var(--line);
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }

    .time-head {
      text-align: center;
      border-left: 1px solid var(--line);
      background: #fbfcfd;
    }

    .project-name {
      color: var(--text);
      background: #fff;
    }

    .project-name strong,
    .project-name span {
      display: block;
    }

    .project-name span {
      margin-top: 4px;
      color: var(--muted);
      font-weight: 500;
    }

    .project-date {
      text-align: right;
      background: #fff;
    }

    .project-track {
      grid-column: span 6;
      position: relative;
      height: 64px;
      border-left: 1px solid var(--line);
      border-bottom: 1px solid var(--line);
      background:
        linear-gradient(90deg, transparent 0 calc(16.666% - 1px), rgba(17, 24, 39, 0.08) calc(16.666% - 1px) 16.666%, transparent 16.666% calc(33.333% - 1px), rgba(17, 24, 39, 0.08) calc(33.333% - 1px) 33.333%, transparent 33.333% calc(50% - 1px), rgba(17, 24, 39, 0.08) calc(50% - 1px) 50%, transparent 50% calc(66.666% - 1px), rgba(17, 24, 39, 0.08) calc(66.666% - 1px) 66.666%, transparent 66.666% calc(83.333% - 1px), rgba(17, 24, 39, 0.08) calc(83.333% - 1px) 83.333%, transparent 83.333%),
        #f7f9fb;
    }

    .overlap-zone {
      position: absolute;
      top: 0;
      bottom: 0;
      left: 50%;
      width: 31%;
      border-left: 1px solid rgba(220, 38, 38, 0.18);
      border-right: 1px solid rgba(220, 38, 38, 0.18);
      background: rgba(220, 38, 38, 0.055);
      pointer-events: none;
    }

    .timebar {
      position: absolute;
      top: 20px;
      height: 24px;
      border-radius: 7px;
      background: #111827;
      box-shadow: 0 8px 18px rgba(17, 24, 39, 0.12);
    }

    .timebar.done {
      background: var(--green);
    }

    .timebar.warn {
      background: var(--amber);
    }

    .timebar.bad {
      background: var(--red);
    }

    .timebar.recover {
      background: var(--cyan);
    }

    .milestone-pin {
      position: absolute;
      top: 12px;
      width: 2px;
      height: 40px;
      border-radius: 999px;
      background: rgba(17, 24, 39, 0.24);
    }

    .milestone-pin::after {
      content: "";
      position: absolute;
      top: -2px;
      left: -4px;
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: #fff;
      border: 2px solid #111827;
    }

    .activity-list {
      overflow: hidden;
    }

    .activity {
      display: grid;
      grid-template-columns: 28px 1fr 82px;
      gap: 12px;
      padding: 15px 16px;
      border-bottom: 1px solid var(--line);
      align-items: start;
    }

    .activity:last-child {
      border-bottom: 0;
    }

    .activity-icon {
      width: 28px;
      height: 28px;
      border-radius: 8px;
      background: #eef1f5;
      position: relative;
    }

    .activity-icon::after {
      content: "";
      position: absolute;
      inset: 9px;
      border-radius: 50%;
      background: #111827;
    }

    .activity strong {
      display: block;
      font-size: 13px;
    }

    .activity span {
      display: block;
      margin-top: 4px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.45;
    }

    .activity time {
      color: var(--faint);
      font-size: 12px;
      text-align: right;
    }

    button {
      font-family: inherit;
    }

    .primary-button,
    .icon-button,
    .project-row {
      cursor: pointer;
    }

    .project-row:hover td {
      background: #fbfcfd;
    }

    .project-row:hover td:first-child {
      background: #fff;
    }

    .overlay {
      position: fixed;
      inset: 0;
      z-index: 20;
      display: none;
      background: rgba(17, 24, 39, 0.28);
      backdrop-filter: blur(6px);
    }

    .overlay.open {
      display: block;
    }

    .drawer {
      position: fixed;
      top: 0;
      right: 0;
      z-index: 30;
      display: flex;
      flex-direction: column;
      width: 520px;
      max-width: calc(100vw - 40px);
      height: 100vh;
      background: #fff;
      border-left: 1px solid var(--line);
      box-shadow: -24px 0 60px rgba(15, 23, 42, 0.16);
      transform: translateX(100%);
      transition: transform 180ms ease;
    }

    .drawer.open {
      transform: translateX(0);
    }

    .drawer-head,
    .drawer-foot,
    .modal-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      padding: 18px 20px;
      border-bottom: 1px solid var(--line);
      background: #fff;
    }

    .drawer-head h3,
    .modal-head h3 {
      margin: 0;
      font-size: 16px;
    }

    .drawer-head p {
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 12px;
    }

    .drawer-actions {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .drawer-body {
      overflow: auto;
      padding: 18px 20px 22px;
    }

    .change-log-view {
      display: grid;
      gap: 14px;
    }

    .change-overview {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }

    .change-log-list {
      display: grid;
      gap: 10px;
    }

    .change-log-item {
      display: grid;
      gap: 8px;
      padding: 13px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
    }

    .change-log-top {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      color: var(--muted);
      font-size: 11px;
      font-weight: 700;
    }

    .change-log-title {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 760;
    }

    .change-log-item p {
      margin: 0;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.55;
    }

    .change-log-meta {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      color: var(--muted);
      font-size: 11px;
    }

    .change-log-meta strong {
      color: #374151;
    }

    .drawer-foot {
      margin-top: auto;
      border-top: 1px solid var(--line);
      border-bottom: 0;
    }

    .ghost-button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      height: 36px;
      padding: 0 13px;
      border-radius: 8px;
      border: 1px solid var(--line-strong);
      background: #fff;
      color: #374151;
      font-size: 13px;
      font-weight: 650;
      cursor: pointer;
    }

    .close-button {
      width: 34px;
      height: 34px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      color: var(--muted);
      font-size: 18px;
      cursor: pointer;
    }

    .form-section {
      margin-bottom: 22px;
    }

    .form-section h4 {
      margin: 0 0 12px;
      font-size: 13px;
    }

    .form-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }

    .field {
      display: grid;
      gap: 6px;
    }

    .field.full {
      grid-column: 1 / -1;
    }

    .field label {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      width: fit-content;
      color: #4b5563;
      font-size: 12px;
      font-weight: 700;
    }

    .help-tip {
      position: relative;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 16px;
      height: 16px;
      border: 1px solid var(--line-strong);
      border-radius: 50%;
      background: #fff;
      color: var(--muted);
      font-size: 10px;
      line-height: 1;
      font-weight: 800;
      cursor: help;
    }

    .help-tip::after {
      content: attr(data-tooltip);
      position: absolute;
      left: 50%;
      bottom: calc(100% + 8px);
      z-index: 50;
      width: max-content;
      max-width: 260px;
      padding: 8px 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #111827;
      color: #fff;
      font-size: 11px;
      line-height: 1.45;
      font-weight: 560;
      box-shadow: 0 12px 28px rgba(15, 23, 42, 0.16);
      opacity: 0;
      pointer-events: none;
      transform: translate(-50%, 4px);
      transition: opacity 120ms ease, transform 120ms ease;
      white-space: normal;
    }

    .help-tip::before {
      content: "";
      position: absolute;
      left: 50%;
      bottom: calc(100% + 3px);
      z-index: 51;
      width: 8px;
      height: 8px;
      background: #111827;
      opacity: 0;
      pointer-events: none;
      transform: translate(-50%, 4px) rotate(45deg);
      transition: opacity 120ms ease, transform 120ms ease;
    }

    .help-tip:hover::after,
    .help-tip:hover::before,
    .help-tip:focus-visible::after,
    .help-tip:focus-visible::before {
      opacity: 1;
      transform: translate(-50%, 0);
    }

    .help-tip:focus-visible {
      outline: 2px solid rgba(37, 99, 235, 0.26);
      outline-offset: 2px;
    }

    .readonly-metric {
      min-height: 38px;
      padding: 9px 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f6f8fb;
      color: #111827;
      font-size: 13px;
      font-weight: 760;
    }

    .field input,
    .field select,
    .field textarea {
      width: 100%;
      min-height: 38px;
      border: 1px solid var(--line-strong);
      border-radius: 8px;
      padding: 8px 10px;
      color: var(--text);
      background: #fff;
      font: inherit;
      font-size: 13px;
    }

    .field textarea {
      min-height: 76px;
      resize: vertical;
    }

    .decision-summary {
      display: grid;
      gap: 10px;
      padding: 14px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfd;
    }

    .summary-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }

    .summary-tile {
      padding: 10px;
      border-radius: 8px;
      background: #fff;
      border: 1px solid var(--line);
    }

    .summary-tile span {
      display: block;
      color: var(--muted);
      font-size: 11px;
      font-weight: 700;
    }

    .summary-tile strong {
      display: block;
      margin-top: 6px;
      font-size: 18px;
    }

    .modal {
      position: fixed;
      top: 50%;
      left: 50%;
      z-index: 35;
      display: none;
      width: 720px;
      max-width: calc(100vw - 64px);
      max-height: calc(100vh - 80px);
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: 10px;
      background: #fff;
      box-shadow: var(--shadow);
      transform: translate(-50%, -50%);
    }

    .modal.open {
      display: block;
    }

    .modal-body {
      max-height: calc(100vh - 156px);
      overflow: auto;
      padding: 20px;
    }

    .guide-table {
      width: 100%;
      min-width: 0;
      margin: 12px 0 18px;
    }

    .guide-table td,
    .guide-table th {
      height: auto;
      padding: 10px;
      position: static;
      box-shadow: none;
    }

    .guide-table th::after,
    .guide-table td::after {
      content: none;
    }

    @media (max-width: 1250px) {
      body {
        min-width: 1024px;
      }

      .shell {
        grid-template-columns: 220px minmax(0, 1fr);
      }

      .content {
        padding-left: 24px;
        padding-right: 24px;
      }

      .kpi-grid {
        grid-template-columns: repeat(4, 1fr);
      }

      .attention-grid {
        grid-template-columns: repeat(2, 1fr);
      }
    }

/* ===== compat aliases: map legacy tokens -> 公版 tokens (so existing inline styles adopt 公版 colors) ===== */
:root{
  --bg2:#eceef2;
  --pan:var(--panel);--pan2:var(--panel-soft);
  --ink:var(--text);--ink2:var(--muted);--mut:var(--faint);
  --bd:var(--line);--bd2:var(--line-strong);
  --acc:var(--blue);--g:var(--green);--a:var(--amber);--r:var(--red);
  --track:#eceef2;--glass:rgba(255,255,255,.85);--shadow-s:var(--soft-shadow);
  --gbg:rgba(15,159,110,.10);--abg:rgba(183,121,31,.12);--rbg:rgba(220,38,38,.10);--accbg:rgba(37,99,235,.10);
  --cellpad:11px;
}
body[data-density="compact"]{--cellpad:6px}
/* keep report chart animations */
@keyframes riseIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes growBar{from{transform:scaleY(0)}to{transform:scaleY(1)}}
a{color:inherit}
button{font-family:inherit}
input{font-family:inherit}
@media print{ .noprint{display:none !important} body{background:#fff !important;min-width:0 !important} main{padding-top:24px !important} }
</style></head>
<body data-theme="light" data-density="comfortable">
<div id="app"></div>
<script>
(function(){
"use strict";
var DATA = /*__DATA__*/null;
if(!DATA){ document.getElementById("app").innerHTML="<p style='padding:40px;font-family:sans-serif'>無資料</p>"; return; }

var PROJECTS = DATA.projects;
var BT = DATA.benefitTargets;
var BASE = DATA.baseUrl;
var TODAY = new Date(DATA.today[0], DATA.today[1]-1, DATA.today[2]);
var CUR_YEAR = DATA.today[0], CUR_MONTH = DATA.today[1]-1;

// ---------- 工具（鏡射 report_data.js） ----------
function D(s){ return s ? new Date(s+"T00:00:00") : null; }
function ISO(d){ return d ? d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0") : "—"; }
function fmtNum(v){ var f=Number(v)||0; if(Math.abs(f-Math.round(f))<1e-9) return Math.round(f).toLocaleString("en-US"); return f.toLocaleString("en-US",{minimumFractionDigits:1,maximumFractionDigits:1}); }
function pct(n,d){ return d ? (n/d)*100 : 0; }
function esc(s){ return String(s==null?"":s).replace(/[&<>"]/g,function(c){ return {"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;"}[c]; }); }
function inWin(d,w){ return !!d && d>=w.s && d<=w.e; }

function periodWindow(mode){
  var t=TODAY;
  if(mode==="year") return { s:new Date(t.getFullYear(),0,1), e:new Date(t.getFullYear(),11,31), label:t.getFullYear()+" 年" };
  if(mode==="month"){
    var s=new Date(t.getFullYear(),t.getMonth(),1);
    var e=new Date(t.getFullYear(),t.getMonth()+1,0);
    return { s:s, e:e, label:t.getFullYear()+"-"+String(t.getMonth()+1).padStart(2,"0")+" 月" };
  }
  var dow=(t.getDay()+6)%7;
  var s2=new Date(t); s2.setDate(t.getDate()-dow);
  var e2=new Date(s2); e2.setDate(s2.getDate()+6);
  var tmp=new Date(t); tmp.setDate(t.getDate()+3-dow);
  var wk=Math.ceil((((tmp-new Date(tmp.getFullYear(),0,1))/86400000)+1)/7);
  return { s:s2, e:e2, label:tmp.getFullYear()+" 年 第 "+wk+" 週（"+ISO(s2)+"~"+ISO(e2)+"）" };
}

function decorate(p){
  var due=D(p.currentDue), comp=D(p.compDate);
  var completion=p.total?p.closed/p.total:0;
  var overdueOpen=!!(due && due<TODAY && !p.done && !p.noTargetDue);
  var overdueDays=overdueOpen?Math.round((TODAY-due)/86400000):0;
  var realized=p.done?p.benefit:p.benefit*completion;
  var o={}; for(var k in p) o[k]=p[k];
  o.completion=completion; o.overdueOpen=overdueOpen; o.overdueDays=overdueDays; o.realized=realized;
  o.dueD=due; o.compD=comp; o.baseD=D(p.baselineDue); o.createdD=D(p.created);
  o.isOk=p.done && p.onTimeCur; o.isPaused=!!p.paused;
  return o;
}

function computeView(mode){
  var w=periodWindow(mode);
  var all=PROJECTS.map(decorate);
  // 全域篩選：e-project 勾選 + 專案類別分頁（作用於整份報表所有下游集合）
  all=all.filter(function(p){
    if(state.eOnly && !p.eproject) return false;
    if(state.cats.length && state.cats.indexOf(p.category||"")<0) return false;
    return true;
  });
  var inScope=all.filter(function(p){ return inWin(p.dueD,w); });
  var projOk=inScope.filter(function(p){ return p.isOk; });
  var projPaused=inScope.filter(function(p){ return p.isPaused; });
  var projBad=inScope.filter(function(p){ return !p.isOk && !p.isPaused; });
  var benScope=inScope.filter(function(p){ return p.benefit>0; });
  var benHit=benScope.filter(function(p){ return p.done; });
  var benMiss=benScope.filter(function(p){ return !p.done; });
  var schedRows=[];
  all.forEach(function(p){ p.schedEvents.forEach(function(ev){ if(inWin(D(ev.at),w)) schedRows.push({p:p,ev:ev}); }); });
  schedRows.sort(function(a,b){ return a.ev.at<b.ev.at?1:-1; });
  var newProjs=all.filter(function(p){ return inWin(p.createdD,w); }).sort(function(a,b){ return a.created<b.created?1:-1; });
  var benNoteRows=[];
  all.forEach(function(p){ p.benefitNotes.forEach(function(n){ if(inWin(D(n.at),w)) benNoteRows.push({p:p,n:n}); }); });
  benNoteRows.sort(function(a,b){ return a.n.at<b.n.at?1:-1; });
  var rows=inScope.slice().sort(function(a,b){
    var ka=[!a.overdueOpen,a.center,a.division,a.dept].join("|");
    var kb=[!b.overdueOpen,b.center,b.division,b.dept].join("|");
    return ka<kb?-1:ka>kb?1:0;
  });
  var benRows=benScope.slice().sort(function(a,b){
    var ka=[a.done,a.center,a.division].join("|");
    var kb=[b.done,b.center,b.division].join("|");
    return ka<kb?-1:ka>kb?1:0;
  });
  return { mode:mode, window:w, all:all, inScope:inScope, rows:rows, projOk:projOk, projPaused:projPaused,
    projBad:projBad, benScope:benScope, benRows:benRows, benHit:benHit, benMiss:benMiss,
    schedRows:schedRows, newProjs:newProjs, benNoteRows:benNoteRows };
}

function overviewAgg(all,levelKey){
  var agg={};
  all.forEach(function(p){
    var key=p[levelKey]||"（未分類）";
    var d=agg[key]||(agg[key]={n:0,ontime:0,ben:0,benhit:0,subs:{}});
    d.n+=1;
    var sub=levelKey==="center"?p.division:levelKey==="division"?p.dept:p.name;
    d.subs[sub]=1;
    if(p.onTimeCur) d.ontime+=1;
    if(p.benefit>0){ d.ben+=1; if(p.done) d.benhit+=1; }
  });
  var subWord={center:"個處",division:"個部",dept:"個專案"}[levelKey];
  return Object.keys(agg).sort().map(function(name){
    var d=agg[name];
    return { name:name, n:d.n, ontime:d.ontime, otp:pct(d.ontime,d.n), benhit:d.benhit, ben:d.ben,
      bp:pct(d.benhit,d.ben), subs:Object.keys(d.subs).length, subWord:subWord };
  });
}

// ---------- 狀態 ----------
var state={ mode:"year", level:"division", projSt:"all", themeOverride:null,
  projQuery:"", projShowAll:false, benShowAll:false, benSt:"all", orgFilter:null,
  eOnly:false, cats:[], _focus:false };
var SECS=["sec-overview","sec-projects","sec-sched","sec-new","sec-benefit"];
function effTheme(){ return state.themeOverride || "light"; }

// ---------- 渲染 ----------
function seg(list,cur){
  return list.map(function(it){
    var on=cur===it[0];
    return { val:it[0], label:it[1], bg:on?"var(--ink)":"transparent",
      fg:on?"var(--bg)":"var(--ink2)", sh:on?"var(--shadow-s)":"none" };
  });
}

// 月度圖：目標/實際長條 + 逐月累積折線（預期/實際）。targets 為 null 時只畫實際值。
// cfg: { title, projects, targets(陣列|null), valOf(p), unit, actColor, expColor }
function monthlyComboChart(cfg){
  var real=new Array(12).fill(0);
  cfg.projects.forEach(function(p){
    if(p.done && p.compDate && p.compDate.indexOf(String(CUR_YEAR))===0)
      real[parseInt(p.compDate.slice(5,7),10)-1]+=cfg.valOf(p);
  });
  var hasT=!!cfg.targets, T=hasT?cfg.targets:[];
  var maxV=Math.max.apply(null,(hasT?T:[]).concat(real).concat([1]));
  var cumR=[],cr=0,i;
  for(i=0;i<12;i++){ cr+=real[i]; cumR.push(cr); }
  var cumT=null;
  if(hasT){ cumT=[]; var ct=0; for(i=0;i<12;i++){ ct+=T[i]; cumT.push(ct); } }
  var cumMax=Math.max(cumR[11], hasT?cumT[11]:0, 1);
  var u=cfg.unit||"";
  // 金額欄位（$）過大時以 M（百萬）/ 億 縮寫；其餘單位（人月）用原值
  function money(x){
    if(u==="$"){
      var a=Math.abs(x);
      if(a>=1e6) return "$"+(x/1e6).toFixed(1).replace(/\.0$/,"")+"M";
      if(a>=1e4) return "$"+Math.round(x/1e3)+"K";
      return "$"+fmtNum(x);
    }
    return fmtNum(x)+u;
  }
  function xN(k){ return ((k+0.5)/12*100).toFixed(2); }
  function yN(val){ return ((1-val/cumMax)*100).toFixed(2); }
  var ptsR=cumR.map(function(v,k){ return xN(k)+","+yN(v); }).join(" ");
  var ptsT=hasT?cumT.map(function(v,k){ return xN(k)+","+yN(v); }).join(" "):"";

  var h=[];
  h.push('<div class="panel" style="padding:20px 24px">');
  // 標題 + 圖例
  h.push('<div style="display:flex;align-items:baseline;gap:14px;margin-bottom:16px;flex-wrap:wrap"><h2 style="margin:0;font:700 17px \'Inter\',\'Noto Sans TC\',sans-serif">'+esc(cfg.title)+'</h2>');
  h.push('<div style="display:flex;gap:12px;margin-left:auto;font-size:12px;color:var(--mut);flex-wrap:wrap">');
  if(hasT) h.push('<span style="display:inline-flex;align-items:center;gap:6px"><span style="width:10px;height:10px;border-radius:3px;background:var(--track);border:1px solid var(--bd2)"></span>目標</span>');
  h.push('<span style="display:inline-flex;align-items:center;gap:6px"><span style="width:10px;height:10px;border-radius:3px;background:var(--acc)"></span>已實現</span>');
  if(hasT) h.push('<span style="display:inline-flex;align-items:center;gap:6px"><span style="width:14px;border-top:2px dashed '+cfg.expColor+'"></span>預期累計</span>');
  h.push('<span style="display:inline-flex;align-items:center;gap:6px"><span style="width:14px;border-top:2px solid '+cfg.actColor+'"></span>實際累計</span>');
  h.push('</div></div>');

  // 圖體：relative wrapper（右側 52px 留給次軸刻度）
  h.push('<div style="position:relative;height:150px">');
  // 次軸格線（跨長條區）+ 右側刻度值
  [[0,cumMax],[50,cumMax/2],[100,0]].forEach(function(t){
    h.push('<div style="position:absolute;left:0;right:52px;top:'+t[0]+'%;border-top:1px solid var(--bd);opacity:.4;pointer-events:none"></div>');
    h.push('<div style="position:absolute;right:0;top:'+t[0]+'%;transform:translateY(-50%);width:48px;text-align:right;font-size:9.5px;color:var(--mut);pointer-events:none">'+money(t[1])+'</div>');
  });
  // 長條 grid（12 欄，占滿右軸以外區域）
  h.push('<div style="position:absolute;inset:0 52px 0 0;display:grid;grid-template-columns:repeat(12,1fr);gap:10px;align-items:end">');
  for(i=0;i<12;i++){
    var tH=Math.max(2,Math.round((hasT?T[i]:0)/maxV*100))+"%";
    var rH=Math.max(real[i]?2:0,Math.round(real[i]/maxV*100))+"%";
    var tip=(i+1)+" 月"+(hasT?(" 目標 "+money(T[i])+"｜"):" ")+"實際 "+money(real[i])+"｜累積 "+money(cumR[i]);
    var inner='';
    if(hasT) inner+='<div style="flex:1;background:var(--track);border:1px solid var(--bd);border-radius:4px 4px 0 0;height:'+tH+';transform-origin:bottom;animation:growBar .7s ease both"></div>';
    inner+='<div style="flex:1;background:var(--acc);border-radius:4px 4px 0 0;height:'+rH+';transform-origin:bottom;animation:growBar .7s .15s ease both"></div>';
    h.push('<div style="position:relative;height:150px" title="'+esc(tip)+'"><div style="position:absolute;inset:auto 0 0 0;display:flex;gap:3px;align-items:end;height:100%">'+inner+'</div></div>');
  }
  h.push('</div>');
  // 折線 + 節點：同放在一個「會撐滿」的 box（inset 對 div 有效）；SVG 必須 width/height=100% 才會吃到尺寸
  h.push('<div style="position:absolute;inset:0 52px 0 0;pointer-events:none;overflow:visible">');
  h.push('<svg width="100%" height="100%" viewBox="0 0 100 100" preserveAspectRatio="none" style="display:block;overflow:visible">');
  if(hasT) h.push('<polyline fill="none" stroke="'+cfg.expColor+'" stroke-width="2" stroke-dasharray="4 3" vector-effect="non-scaling-stroke" points="'+ptsT+'"></polyline>');
  h.push('<polyline fill="none" stroke="'+cfg.actColor+'" stroke-width="2" vector-effect="non-scaling-stroke" points="'+ptsR+'"></polyline>');
  h.push('</svg>');
  function nodes(arr,incr,color,above){
    arr.forEach(function(v,k){
      var left=xN(k)+'%', top=yN(v)+'%';
      h.push('<div style="position:absolute;left:'+left+';top:'+top+';width:7px;height:7px;border-radius:50%;background:'+color+';transform:translate(-50%,-50%);box-shadow:0 0 0 2px var(--pan)"></div>');
      if(k===11 || incr[k]>0)
        h.push('<div style="position:absolute;left:'+left+';top:'+top+';transform:translate(-50%,'+(above?"-160%":"60%")+');font-size:9px;color:'+color+';white-space:nowrap;font-variant-numeric:tabular-nums">'+money(v)+'</div>');
    });
  }
  if(hasT) nodes(cumT,T,cfg.expColor,true);
  nodes(cumR,real,cfg.actColor,false);
  h.push('</div>');
  h.push('</div>');
  // 月份標籤
  h.push('<div style="display:grid;grid-template-columns:repeat(12,1fr);gap:10px;margin-top:8px;padding-right:52px">');
  for(i=0;i<12;i++){
    var lc=i===CUR_MONTH?"var(--ink)":"var(--mut)", lw=i===CUR_MONTH?"700":"400";
    h.push('<div style="text-align:center;font-size:11px;color:'+lc+';font-weight:'+lw+'">'+(i+1)+'月</div>');
  }
  h.push('</div>');
  h.push('</div>');
  return h.join("");
}

function render(){
  var dark=effTheme()==="dark";
  document.body.dataset.theme=effTheme();

  // 專案類別分頁（由現有資料的相異類別動態產生）＋ stale 還原
  var catSet={}; PROJECTS.forEach(function(p){ var c=(p.category||"").trim(); if(c) catSet[c]=1; });
  var catList=Object.keys(catSet).sort();
  state.cats=state.cats.filter(function(c){ return catList.indexOf(c)>=0; });  // 移除已消失的類別

  var v=computeView(state.mode);
  var C=2*Math.PI*54;
  var okRate=pct(v.projOk.length,v.inScope.length);
  var benRate=pct(v.benHit.length,v.benScope.length);
  function dash(r){ return (Math.max(0,Math.min(100,r))/100*C).toFixed(1)+" "+C.toFixed(1); }

  // 省人 / 省錢 圓餅（依專案數；來源 v.all＝全域篩選後、不受期間視窗限制）
  var pb=[0,0,0,0];  // 0省人only 1省錢only 2兩者 3其他
  v.all.forEach(function(p){ var m=p.manpower>0, b=p.benefit>0; pb[ m&&b?2 : m?0 : b?1 : 3 ]++; });
  var pTot=v.all.length;
  var pSegs=[
    { label:"省人",      n:pb[0], color:"var(--acc)" },
    { label:"省錢",      n:pb[1], color:"var(--a)" },
    { label:"省人+省錢", n:pb[2], color:"var(--g)" },
    { label:"其他",      n:pb[3], color:"var(--mut)" }
  ];
  var pieArcs="", pieCum=0;
  pSegs.forEach(function(s){
    if(!s.n || !pTot) return;
    var len=(s.n/pTot)*C;
    pieArcs+='<circle cx="64" cy="64" r="54" fill="none" stroke="'+s.color+'" stroke-width="11" stroke-linecap="butt" transform="rotate(-90 64 64)" stroke-dasharray="'+len.toFixed(2)+' '+(C-len).toFixed(2)+'" stroke-dashoffset="'+(-pieCum).toFixed(2)+'" style="transition:stroke-dasharray .9s cubic-bezier(.2,.8,.2,1)"></circle>';
    pieCum+=len;
  });

  var orgF=state.orgFilter;
  function orgMatch(p){ return !orgF || p[orgF.key]===orgF.name; }

  // 各層級卡
  var lvlCards=overviewAgg(v.all,state.level);

  // 各處表現
  var divBars=overviewAgg(v.all,"division").map(function(d){
    return { name:d.name, ontime:d.ontime, n:d.n, rate:Math.round(d.otp), w:Math.round(d.otp)+"%",
      color:d.otp>=80?"var(--g)":d.otp>=50?"var(--a)":"var(--r)" };
  });

  // 專案篩選
  var q=state.projQuery.trim().toLowerCase();
  var visibleAll=v.rows.filter(function(p){
    var stOk = state.projSt==="all"?true : state.projSt==="ok"?p.isOk : state.projSt==="paused"?p.isPaused : (!p.isOk && !p.isPaused);
    return stOk && orgMatch(p) && (!q || (p.name+p.center+p.division+p.dept).toLowerCase().indexOf(q)>=0);
  });
  var PROJ_LIMIT=8;
  var projHasMore=visibleAll.length>PROJ_LIMIT;
  var visible=(state.projShowAll||!projHasMore)?visibleAll:visibleAll.slice(0,PROJ_LIMIT);

  // 效益篩選
  var benAll=v.benRows.filter(function(p){
    return (state.benSt==="all"?true:state.benSt==="ok"?p.done:!p.done) && orgMatch(p);
  });
  var BEN_LIMIT=8;
  var benHasMore=benAll.length>BEN_LIMIT;
  var benVisible=(state.benShowAll||!benHasMore)?benAll:benAll.slice(0,BEN_LIMIT);

  var benPromisedT=v.benScope.reduce(function(s,p){ return s+p.benefit; },0);
  var benRealizedT=v.benScope.reduce(function(s,p){ return s+p.realized; },0);

  // ===== 組 HTML =====
  var H=[];

  // ===== 公版 shell：sidebar ＋ main(topbar ＋ content) =====
  var modeTabs=seg([["year","年"],["month","月"],["week","週"]],state.mode);
  var navDefs=[["sec-overview","總覽",""],["sec-projects","專案",v.inScope.length],
    ["sec-sched","時程異動",v.schedRows.length],["sec-new","新增專案",v.newProjs.length],
    ["sec-benefit","效益",v.benScope.length]];
  H.push('<div class="shell">');
  H.push('<aside class="sidebar noprint">');
  H.push('<div class="brand"><div class="mark"></div><div><strong>高階治理報表</strong><span>中心 · 處 · 部 ｜ OpenProject</span></div></div>');
  H.push('<nav class="nav">');
  navDefs.forEach(function(n){
    var cnt=n[2]===""?"":'<span id="navcnt-'+n[0]+'" style="margin-left:auto;font-size:11px;color:var(--faint);font-variant-numeric:tabular-nums">'+n[2]+'</span>';
    H.push('<a id="navlink-'+n[0]+'" href="#'+n[0]+'"><span class="dot"></span>'+n[1]+cnt+'</a>');
  });
  H.push('</nav>');
  H.push('</aside>');
  H.push('<main class="main">');
  H.push('<header class="topbar noprint">');
  H.push('<div class="search">'+esc(v.window.label)+' ｜ 執行摘要</div>');
  H.push('<div class="toolbar">');
  H.push('<div class="segmented">');
  modeTabs.forEach(function(t){ H.push('<span data-act="mode" data-val="'+t.val+'" class="'+(t.val===state.mode?"active":"")+'">'+t.label+'</span>'); });
  H.push('</div>');
  H.push('<a class="ghost-button" href="/settings">⚙ 設定</a>');
  H.push('<a class="ghost-button" href="/refresh">↻ 重新整理</a>');
  H.push('<button class="ghost-button" data-act="print">列印 / PDF</button>');
  H.push('</div>');
  H.push('</header>');
  H.push('<div class="content">');

  // 狀態橫幅（demo / err）
  if(DATA.demo){
    H.push('<div class="noprint" style="background:var(--abg);border:1px solid var(--a);color:var(--a);border-radius:12px;padding:12px 16px;margin-bottom:16px;font-size:13px">⚠ 目前為 <b>DEMO 模式</b>（未連上 OpenProject 或使用範例網址）。於設定填入正式 URL / API Key 後即帶入真實資料。</div>');
  }
  if(DATA.err){
    H.push('<div class="noprint" style="background:var(--rbg);border:1px solid var(--r);color:var(--r);border-radius:12px;padding:12px 16px;margin-bottom:16px;font-size:13px">資料讀取發生問題：'+esc(DATA.err)+'（顯示現有快取 / 部分資料）</div>');
  }

  // ===== 全域篩選：僅 e-project + 專案類別（多選）=====
  H.push('<div class="noprint" style="display:flex;flex-wrap:wrap;align-items:center;gap:8px 10px;margin-bottom:20px">');
  H.push('<span style="font-size:12px;color:var(--muted);font-weight:700;letter-spacing:.02em">篩選</span>');
  H.push('<label data-act="toggle" data-val="eOnly" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;user-select:none;padding:6px 11px;border:1px solid '+(state.eOnly?"var(--blue)":"var(--line)")+';border-radius:8px;background:'+(state.eOnly?"var(--accbg)":"#fff")+'"><input type="checkbox" '+(state.eOnly?"checked":"")+' style="pointer-events:none;width:14px;height:14px;accent-color:var(--blue)"><span style="font-size:12.5px;color:var(--text)">僅 e-project</span></label>');
  if(catList.length){
    H.push('<span style="width:1px;height:18px;background:var(--line);margin:0 3px"></span>');
    H.push('<span style="font-size:12px;color:var(--muted)">類別</span>');
    catList.forEach(function(c){
      var on=state.cats.indexOf(c)>=0;
      H.push('<label data-act="cattoggle" data-val="'+esc(c)+'" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;user-select:none;padding:6px 11px;border:1px solid '+(on?"var(--blue)":"var(--line)")+';border-radius:8px;background:'+(on?"var(--accbg)":"#fff")+'"><input type="checkbox" '+(on?"checked":"")+' style="pointer-events:none;width:14px;height:14px;accent-color:var(--blue)"><span style="font-size:12.5px;color:var(--text)">'+esc(c)+'</span></label>');
    });
    if(state.cats.length) H.push('<button data-act="catclear" style="border:none;background:none;color:var(--muted);cursor:pointer;font-size:12px;padding:6px 6px;text-decoration:underline">清除</button>');
  }
  H.push('</div>');

  // ===== 總覽 =====
  H.push('<section id="sec-overview" style="scroll-margin-top:122px;animation:riseIn .5s ease both">');
  // ----- Hero：標題 + 健康度 -----
  var healthPct=Math.round(okRate), benPct=Math.round(benRate);
  var healthScore=Math.round((okRate+benRate)/2);
  var scoreTone=healthScore>=80?"var(--green)":healthScore>=50?"var(--amber)":"var(--red)";
  function _m(x){ return Math.abs(x)>=1e6 ? "$"+(x/1e6).toFixed(1).replace(/\.0$/,"")+"M" : "$"+fmtNum(x); }
  H.push('<div class="hero">');
  H.push('<div><p class="eyebrow"><span class="pulse"></span>'+esc(v.window.label)+' ｜ 執行摘要</p>');
  H.push('<h1 style="margin:0;font-size:22px;font-weight:800;line-height:1.35;max-width:640px">本期應完成 '+v.inScope.length+' 個專案，如期完成率 '+healthPct+'%、效益達標率 '+benPct+'%。</h1>');
  H.push('<p>產表 '+esc(DATA.generated)+' ｜ 來源 '+esc(BASE||"（未設定）")+' ｜ 已排除已終止專案</p></div>');
  H.push('<div class="health-strip"><div class="score-row"><strong>整體健康度</strong><div class="score" style="color:'+scoreTone+'">'+healthScore+'</div></div>');
  H.push('<div class="meter"><span style="width:'+healthScore+'%"></span></div>');
  H.push('<div class="health-meta"><div><b>'+v.inScope.length+'</b><span>應完成</span></div><div><b>'+v.projOk.length+'</b><span>如期</span></div><div><b>'+(v.projBad.length+v.projPaused.length)+'</b><span>需關注</span></div></div></div>');
  H.push('</div>');

  // ----- 高階摘要 KPI -----
  var okTone=healthPct>=80?"":healthPct>=50?"warn":"bad";
  var benTone=benPct>=80?"":benPct>=50?"warn":"bad";
  H.push('<div class="section-head"><div><h2>高階摘要</h2><p>專案如期、效益達成、待關注一覽（已排除已終止專案）。</p></div></div>');
  H.push('<div class="kpi-grid">');
  H.push('<article class="kpi-card" data-act="go" data-sec="sec-projects" data-patch=\'{"projSt":"bad"}\' style="cursor:pointer"><div class="kpi-label">如期完成率 <span class="status-dot '+okTone+'"></span></div><div class="kpi-value">'+healthPct+'%</div><div class="kpi-note">本期應完成 '+v.inScope.length+' 個，如期 '+v.projOk.length+' 個、未如期 '+v.projBad.length+' 個。</div></article>');
  H.push('<article class="kpi-card" data-act="go" data-sec="sec-benefit" data-patch=\'{"benSt":"bad"}\' style="cursor:pointer"><div class="kpi-label">效益達標率 <span class="status-dot '+benTone+'"></span></div><div class="kpi-value">'+benPct+'%</div><div class="kpi-note">'+v.benScope.length+' 個有效益專案，達標 '+v.benHit.length+' 個。</div></article>');
  H.push('<article class="kpi-card"><div class="kpi-label">承諾效益 <span class="status-dot"></span></div><div class="kpi-value">'+_m(benPromisedT)+'</div><div class="kpi-note">已實現（含進度折算）'+_m(benRealizedT)+'。</div></article>');
  H.push('<article class="kpi-card" data-act="go" data-sec="sec-projects" data-patch=\'{"projSt":"bad"}\' style="cursor:pointer"><div class="kpi-label">未如期 / 逾期 <span class="status-dot '+(v.projBad.length?"bad":"")+'"></span></div><div class="kpi-value">'+v.projBad.length+'</div><div class="kpi-note">另有 '+v.projPaused.length+' 個暫停待命；未如期案需附說明與補救。</div></article>');
  H.push('</div>');

  // ----- 專案效益結構（圓餅） + 待關注 -----
  var alerts=[];
  if(v.projBad.length) alerts.push({label:"專案未如期 / 逾期",cnt:v.projBad.length,color:"var(--red)",bg:"var(--rbg)",sec:"sec-projects",patch:'{"projSt":"bad"}'});
  if(v.benMiss.length) alerts.push({label:"效益未達標",cnt:v.benMiss.length,color:"var(--red)",bg:"var(--rbg)",sec:"sec-benefit",patch:'{"benSt":"bad"}'});
  if(v.projPaused.length) alerts.push({label:"專案暫停待命",cnt:v.projPaused.length,color:"var(--amber)",bg:"var(--abg)",sec:"sec-projects",patch:'{"projSt":"paused"}'});
  if(v.schedRows.length) alerts.push({label:"時程異動",cnt:v.schedRows.length,color:"var(--amber)",bg:"var(--abg)",sec:"sec-sched",patch:'{}'});
  H.push('<div style="display:grid;grid-template-columns:1.05fr 1fr;gap:14px;margin-top:14px">');
  H.push('<div class="panel" style="display:flex;align-items:center;gap:22px">');
  H.push('<div style="position:relative;width:128px;height:128px;flex:none">');
  if(pTot){
    H.push('<svg width="128" height="128" viewBox="0 0 128 128" style="display:block"><circle cx="64" cy="64" r="54" fill="none" stroke="var(--track)" stroke-width="11"></circle>'+pieArcs+'</svg>');
    H.push('<div style="position:absolute;inset:0;display:grid;place-content:center;text-align:center"><div style="font-size:24px;font-weight:800;font-variant-numeric:tabular-nums">'+pTot+'</div><div style="font-size:10.5px;color:var(--muted)">個專案</div></div>');
  }else{
    H.push('<svg width="128" height="128" viewBox="0 0 128 128" style="display:block"><circle cx="64" cy="64" r="54" fill="none" stroke="var(--track)" stroke-width="11"></circle></svg>');
    H.push('<div style="position:absolute;inset:0;display:grid;place-content:center;text-align:center;font-size:12px;color:var(--muted)">無資料</div>');
  }
  H.push('</div>');
  H.push('<div style="display:grid;gap:8px;flex:1"><div style="font-size:13px;font-weight:700;color:var(--muted);margin-bottom:2px">專案效益結構（省人／省錢）</div>');
  pSegs.forEach(function(s){
    H.push('<div style="display:flex;align-items:center;gap:9px"><span style="width:9px;height:9px;border-radius:3px;background:'+s.color+';flex:none"></span><span style="font-size:13px;color:var(--text);flex:1">'+s.label+'</span><span style="font-size:15px;font-weight:750">'+s.n+'</span><span style="font-size:11.5px;color:var(--muted);width:38px;text-align:right">'+Math.round(pct(s.n,pTot))+'%</span></div>');
  });
  H.push('</div></div>');
  H.push('<div class="panel"><div class="section-head" style="margin-bottom:12px"><div><h2 style="font-size:15px">本期待關注</h2></div></div>');
  if(alerts.length){
    H.push('<div style="display:grid;gap:8px">');
    alerts.forEach(function(al){
      H.push('<button data-act="go" data-sec="'+al.sec+'" data-patch=\''+al.patch+'\' style="display:flex;align-items:center;gap:10px;width:100%;text-align:left;background:'+al.bg+';border:1px solid transparent;border-radius:8px;padding:10px 13px;cursor:pointer;font-family:inherit"><span style="width:8px;height:8px;border-radius:50%;background:'+al.color+';flex:none"></span><span style="font-size:13px;color:var(--text)">'+al.label+'</span><span style="margin-left:auto;font-size:17px;font-weight:750;color:'+al.color+'">'+al.cnt+'</span></button>');
    });
    H.push('</div>');
  }else{
    H.push('<div style="display:grid;place-items:center;gap:6px;padding:22px 0;color:var(--green)"><div style="font-size:18px;font-weight:750">全數如期 · 效益達標</div><div style="font-size:12px;color:var(--muted)">本期無紅燈項目</div></div>');
  }
  H.push('</div></div>');

  // 各層級總覽卡
  var lvlTabs=seg([["center","中心"],["division","處"],["dept","部"]],state.level);
  H.push('<div class="section-head" style="margin-top:28px"><div><h2>各層級表現</h2><p>中心 / 處 / 部 的如期與效益達成（全部監控專案 '+v.all.length+' 個）。</p></div>');
  H.push('<div class="segmented noprint">');
  lvlTabs.forEach(function(t){ H.push('<span data-act="level" data-val="'+t.val+'" class="'+(t.val===state.level?"active":"")+'">'+t.label+'</span>'); });
  H.push('</div></div>');
  H.push('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px">');
  if(lvlCards.length){
    lvlCards.forEach(function(c){
      H.push('<div data-act="setorg" data-key="'+esc(state.level)+'" data-name="'+esc(c.name)+'" title="點擊篩選此單位的專案清單" style="background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px 18px;box-shadow:var(--soft-shadow);cursor:pointer;transition:border-color .15s,transform .15s">');
      H.push('<div style="display:flex;align-items:baseline;gap:8px;margin-bottom:10px"><span style="font:700 15px \'Inter\',\'Noto Sans TC\',sans-serif">'+esc(c.name)+'</span><span style="font-size:11.5px;color:var(--mut)">'+c.subs+' '+c.subWord+'</span><span style="margin-left:auto;font-size:11px;color:var(--acc)">篩選 →</span></div>');
      H.push('<div style="display:grid;gap:8px">');
      H.push('<div><div style="display:flex;justify-content:space-between;font-size:12px;color:var(--mut);margin-bottom:4px"><span>如期完成</span><span style="color:var(--ink)">'+c.ontime+'/'+c.n+' · '+Math.round(c.otp)+'%</span></div><div style="height:5px;border-radius:3px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:3px;background:var(--g);width:'+Math.round(c.otp)+'%"></div></div></div>');
      H.push('<div><div style="display:flex;justify-content:space-between;font-size:12px;color:var(--mut);margin-bottom:4px"><span>效益達標</span><span style="color:var(--ink)">'+c.benhit+'/'+c.ben+' · '+Math.round(c.bp)+'%</span></div><div style="height:5px;border-radius:3px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:3px;background:var(--acc);width:'+Math.round(c.bp)+'%"></div></div></div>');
      H.push('</div></div>');
    });
  } else {
    H.push('<div style="color:var(--mut);padding:16px">尚無專案（請確認群組設定與部門對照）</div>');
  }
  H.push('</div>');

  // 月度效益圖 + 各處表現
  H.push('<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,2fr));gap:16px;margin-top:16px">');
  H.push(monthlyComboChart({
    title:CUR_YEAR+' 月度效益 · 目標 vs 實際（含累積）',
    projects:v.all, targets:BT, valOf:function(p){ return p.benefit; },
    unit:"$", actColor:"var(--g)", expColor:"var(--a)"
  }));

  H.push('<div class="panel" style="padding:20px 24px">');
  H.push('<div class="section-head" style="margin-bottom:14px"><div><h2 style="font-size:16px">各處如期表現</h2></div></div>');
  H.push('<div style="display:grid;gap:14px">');
  divBars.forEach(function(d){
    H.push('<div data-act="setorg" data-key="division" data-name="'+esc(d.name)+'" title="點擊篩選此處的專案清單" style="cursor:pointer;border-radius:8px;padding:4px 6px;margin:-4px -6px;transition:background .15s"><div style="display:flex;justify-content:space-between;font-size:13px;margin-bottom:5px"><span style="font-weight:500">'+esc(d.name)+'</span><span style="color:var(--mut)">'+d.ontime+'/'+d.n+' 案如期 · <b style="color:var(--ink)">'+d.rate+'%</b></span></div><div style="height:8px;border-radius:4px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:4px;background:'+d.color+';width:'+d.w+';transition:width .8s ease"></div></div></div>');
  });
  H.push('</div>');
  H.push('<div style="margin-top:18px;padding-top:14px;border-top:1px solid var(--bd);font-size:12px;color:var(--mut);line-height:1.7">部門＝專案自訂欄位；處別 / 中心依設定檔對照彙總。每一數字皆可回溯 OpenProject 佐證。</div>');
  H.push('</div></div>');

  // 月度人力效益圖（只顯示實際值）
  H.push('<div style="margin-top:16px">');
  H.push(monthlyComboChart({
    title:CUR_YEAR+' 月度人力效益 · 實際（含累積）',
    projects:v.all, targets:null, valOf:function(p){ return p.manpower; },
    unit:"人月", actColor:"var(--g)", expColor:null
  }));
  H.push('</div>');
  H.push('</section>');

  // ===== 專案清單 =====
  H.push('<section id="sec-projects" class="section" style="scroll-margin-top:92px">');
  var projFilterDefs=[["all","全部",v.inScope.length],["ok","如期完成",v.projOk.length],["bad","未如期 / 逾期",v.projBad.length],["paused","暫停中",v.projPaused.length]];
  H.push('<div class="section-head"><div><h2>專案追蹤</h2><p>量體、完成比率、目標完成日與未完成說明／補救（完成日落在 '+esc(v.window.label)+'）。</p></div>');
  H.push('<div class="toolbar noprint">');
  H.push('<div class="segmented">');
  projFilterDefs.forEach(function(f){ H.push('<span data-act="projst" data-val="'+f[0]+'" class="'+(state.projSt===f[0]?"active":"")+'">'+f[1]+' '+f[2]+'</span>'); });
  H.push('</div>');
  H.push('<input class="search" style="width:210px;color:var(--text)" data-act="query" value="'+esc(state.projQuery)+'" placeholder="搜尋專案 / 部門…">');
  H.push('</div></div>');
  if(orgF){
    var lvlName={center:"中心",division:"處",dept:"部"}[orgF.key];
    H.push('<div style="margin:-4px 0 12px"><button data-act="clearorg" class="pill blue" style="border:none;cursor:pointer">📌 '+esc(lvlName+"："+orgF.name)+' ✕</button></div>');
  }
  H.push('<div class="panel portfolio-panel">');
  H.push('<table style="min-width:1120px">');
  H.push('<colgroup><col style="width:280px"><col style="width:110px"><col style="width:150px"><col style="width:186px"><col style="width:128px"><col></colgroup>');
  H.push('<thead><tr><th>專案 / 歸屬</th><th>狀態</th><th>完成度</th><th>基準 → 目前完成日</th><th>效益</th><th>說明 / 補救 / 佐證</th></tr></thead><tbody>');
  if(visible.length){
    visible.forEach(function(p){
      var pcls="blue", pill="進行中";
      if(p.done && p.onTimeCur){ pcls="green"; pill="如期完成"; }
      else if(p.done){ pcls="red"; pill="逾期後完成"; }
      else if(p.overdueOpen){ pcls="red"; pill="逾期 "+p.overdueDays+" 天"; }
      else if(p.isPaused){ pcls="amber"; pill="暫停中"; }
      else if(p.noTargetDue){ pcls="amber"; pill="未設完成日"; }
      var moved=p.baselineDue && p.currentDue && p.baselineDue!==p.currentDue;
      var note=p.latestNote||"—";
      if(p.overdueOpen && !p.latestNote) note="（尚無說明留言）";
      if(p.noTargetDue) note="未完成任務皆未填到期日，請 PM 補上。"+(p.latestNote||"");
      var compPct=Math.round(p.completion*100);
      var barColor=p.done?"var(--green)":p.overdueOpen?"var(--red)":"var(--blue)";
      var dueTxt=p.noTargetDue?"未設定":(moved?ISO(p.baseD)+" → "+ISO(p.dueD):ISO(p.dueD));
      var dueSub=p.done?"實際完成 "+ISO(p.compD):moved?"時程曾異動":p.noTargetDue?"請 PM 補上":"目標完成日";
      var remediation=p.done?"":p.remediation;
      var logo=esc((p.name||"·").replace(/[\s\[\]【】]/g,"").slice(0,2)||"PJ");
      H.push('<tr class="project-row">');
      H.push('<td><div class="project-cell"><div class="project-logo">'+logo+'</div><div style="min-width:0"><a href="'+esc(p.wpUrl)+'" target="_blank" style="color:var(--text);text-decoration:none"><strong>'+esc(p.name)+'</strong></a><span>'+esc(p.center+" / "+p.division+" / "+p.dept)+'</span></div></div></td>');
      H.push('<td><span class="pill '+pcls+'">'+esc(pill)+'</span></td>');
      H.push('<td class="progress-cell"><div class="progress-top"><span>'+compPct+'%</span><span>'+p.closed+'/'+p.total+' 項</span></div><div class="progress"><span style="width:'+compPct+'%;background:'+barColor+'"></span></div></td>');
      H.push('<td style="font-variant-numeric:tabular-nums"><div style="font-size:12.5px">'+esc(dueTxt)+'</div><span class="money-note">'+esc(dueSub)+'</span></td>');
      H.push('<td><span class="money">'+(p.benefit>0?_m(p.benefit):"—")+'</span><span class="money-note">'+(p.done?"已實現":p.benefit>0?"進行中":"—")+'</span></td>');
      var nc='<td style="white-space:normal;line-height:1.55;color:var(--muted);font-size:12.5px">';
      if(p.isPaused && p.paused){ nc+='<div style="color:var(--amber);font-weight:650;margin-bottom:3px">⏸ 暫停 '+p.paused.cnt+' 項：'+esc(p.paused.tasks.map(function(t){return t.subject;}).join("、"))+'</div>'; }
      nc+='<span style="color:var(--text)">'+esc(note)+'</span>';
      if(remediation) nc+='<div style="margin-top:5px"><span class="pill amber">補救</span> <span>'+esc(remediation)+'</span></div>';
      nc+='<div style="margin-top:5px"><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:12px;color:var(--blue);text-decoration:none">佐證 · 專案活動 ↗</a></div></td>';
      H.push(nc);
      H.push('</tr>');
    });
  }else{
    H.push('<tr><td colspan="6" style="text-align:center;color:var(--muted);height:80px">本期無符合條件的專案</td></tr>');
  }
  H.push('</tbody></table>');
  if(projHasMore){
    H.push('<button class="noprint" data-act="toggle" data-val="projShowAll" style="display:block;width:100%;border:none;border-top:1px solid var(--line);background:#fafbfc;color:var(--blue);padding:11px;cursor:pointer;font-size:13px;font-weight:600">'+(state.projShowAll?"收合 ▴":"顯示全部 "+visibleAll.length+" 個專案 ▾")+'</button>');
  }
  H.push('</div></section>');

  // ===== 時程異動 =====
  H.push('<section id="sec-sched" class="section" style="scroll-margin-top:92px">');
  H.push('<div class="section-head"><div><h2>時程異動 · 變動管理</h2><p>本期 '+v.schedRows.length+' 筆；每筆載明異動人與依據（誰 commit、依據什麼），可點擊回 OpenProject 原始留言。</p></div></div>');
  if(v.schedRows.length){
    H.push('<div style="display:grid;gap:0;border-left:2px solid var(--bd);margin-left:6px">');
    v.schedRows.forEach(function(row){
      var p=row.p, ev=row.ev;
      var d1=new Date(ev.old), d2=new Date(ev.new);
      var days=ev.old?Math.round((d2-d1)/86400000):0;
      var delta=days?(days>0?"+"+days+" 天":days+" 天"):"";
      var deltaColor=days>0?"var(--r)":"var(--g)";
      H.push('<div style="position:relative;padding:0 0 22px 26px"><span style="position:absolute;left:-6px;top:4px;width:10px;height:10px;border-radius:50%;background:var(--a);box-shadow:0 0 0 4px var(--abg)"></span>');
      H.push('<div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap"><span style="font:700 12.5px \'Inter\',\'Noto Sans TC\',sans-serif;font-variant-numeric:tabular-nums;color:var(--mut)">'+esc(ev.at)+'</span><a href="'+esc(p.wpUrl)+'" target="_blank" style="font:500 14px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span style="font-size:12px;color:var(--mut)">'+esc(p.center+" / "+p.division+" / "+p.dept)+'</span></div>');
      H.push('<div style="margin-top:6px;display:inline-flex;align-items:center;gap:8px;background:var(--pan);border:1px solid var(--bd);border-radius:9px;padding:6px 13px;font-variant-numeric:tabular-nums;font-size:13px"><span style="color:var(--mut);text-decoration:line-through">'+esc(ev.old||"（首次設定）")+'</span><span style="color:var(--a)">→</span><span style="font-weight:700">'+esc(ev.new)+'</span><span style="color:'+deltaColor+';font-size:12px">'+esc(delta)+'</span></div>');
      H.push('<div style="margin-top:6px;font-size:12.5px;color:var(--ink2)">'+esc(ev.user)+' 異動 ｜ 依據：<a href="'+esc(p.actUrl)+'" target="_blank" style="color:var(--acc);text-decoration:none">'+esc(ev.comment||"—")+' ↗</a></div>');
      H.push('</div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:8px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無時程異動</div>');
  }
  H.push('</section>');

  // ===== 新增專案 =====
  H.push('<section id="sec-new" class="section" style="scroll-margin-top:92px">');
  H.push('<div class="section-head"><div><h2>新增專案 · 審批流程</h2><p>本期 '+v.newProjs.length+' 筆；每案含建立紀錄、說明與審批狀態。</p></div></div>');
  if(v.newProjs.length){
    H.push('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px">');
    v.newProjs.forEach(function(p){
      var ap=p.approval, ok=ap.status==="已審批";
      var apLine=ok?(esc(ap.user)+" 於 "+esc(ap.at)+" 核准"+(ap.note?"："+esc(ap.note):"")):("尚待審批（journal 未偵測到核准關鍵字）"+(p.latestNote?"｜"+esc(p.latestNote):""));
      H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:8px;padding:16px 18px;box-shadow:var(--shadow-s)"><div style="display:flex;align-items:center;gap:10px;margin-bottom:8px"><a href="'+esc(p.projUrl)+'" target="_blank" style="font:700 14.5px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span class="pill '+(ok?"green":"amber")+'" style="margin-left:auto">'+esc(ap.status)+'</span></div><div style="font-size:12px;color:var(--mut);margin-bottom:8px;font-variant-numeric:tabular-nums">'+esc(p.center+" / "+p.division+" / "+p.dept)+' ｜ 建立 '+esc(p.created||"—")+'</div><div style="font-size:12.5px;color:var(--ink2);line-height:1.6">'+apLine+'</div><div style="margin-top:6px"><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:11.5px;color:var(--acc);text-decoration:none">佐證 · 專案活動 ↗</a></div></div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:8px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無新增專案</div>');
  }
  H.push('</section>');

  // ===== 效益 =====
  H.push('<section id="sec-benefit" class="section" style="scroll-margin-top:92px">');
  H.push('<div class="section-head"><div><h2>效益追蹤</h2><p>量體、達成比率與未達標說明／補救（本期 '+v.benScope.length+' 案設有效益）。</p></div>');
  var benFilterDefs=[["all","全部",v.benRows.length],["ok","達標",v.benHit.length],["bad","未達標",v.benMiss.length]];
  H.push('<div class="segmented noprint">');
  benFilterDefs.forEach(function(f){ H.push('<span data-act="benst" data-val="'+f[0]+'" class="'+(state.benSt===f[0]?"active":"")+'">'+f[1]+' '+f[2]+'</span>'); });
  H.push('</div></div>');

  var thBase='text-align:left;font:700 11.5px \'Inter\',\'Noto Sans TC\',sans-serif;letter-spacing:.05em;color:var(--muted);border-bottom:1px solid var(--line);background:#fafbfc';
  H.push('<div class="panel" style="padding:0;overflow:hidden">');
  H.push('<table style="width:100%;border-collapse:collapse;min-width:0"><thead><tr>');
  H.push('<th style="padding:12px 16px 12px 22px;'+thBase+'">專案 / 歸屬</th>');
  H.push('<th style="padding:12px 16px;text-align:right;font:700 11.5px \'Noto Sans TC\',sans-serif;letter-spacing:.07em;color:var(--mut);border-bottom:1px solid var(--bd);background:var(--pan2);width:140px">承諾效益</th>');
  H.push('<th style="padding:12px 16px;text-align:right;font:700 11.5px \'Noto Sans TC\',sans-serif;letter-spacing:.07em;color:var(--mut);border-bottom:1px solid var(--bd);background:var(--pan2);width:140px">已實現</th>');
  H.push('<th style="padding:12px 16px;'+thBase+';width:180px">達成率</th>');
  H.push('<th style="padding:12px 22px 12px 16px;'+thBase+'">未達標說明 / 補救</th>');
  H.push('</tr></thead><tbody>');
  if(benVisible.length){
    benVisible.forEach(function(p){
      var rate=Math.round(pct(p.realized,p.benefit));
      var realColor=p.done?"var(--g)":"var(--ink)";
      var barColor=p.done?"var(--g)":rate>=60?"var(--acc)":"var(--r)";
      var edge=p.done?"transparent":"var(--r)";
      var note=p.done?"已達標":(p.latestNote||"（尚無說明留言）");
      var remediation=p.done?"":p.remediation;
      H.push('<tr style="border-left:3px solid '+edge+'">');
      H.push('<td style="padding:var(--cellpad) 16px var(--cellpad) 22px;border-bottom:1px solid var(--bd)"><a href="'+esc(p.projUrl)+'" target="_blank" style="font:500 14px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><div style="font-size:11.5px;color:var(--mut);margin-top:3px">'+esc(p.center+" / "+p.division+" / "+p.dept)+'</div></td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);text-align:right;font:500 13.5px \'Inter\',\'Noto Sans TC\',sans-serif;font-variant-numeric:tabular-nums">$ '+fmtNum(p.benefit)+'</td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);text-align:right;font:700 13.5px \'Inter\',\'Noto Sans TC\',sans-serif;font-variant-numeric:tabular-nums;color:'+realColor+'">$ '+fmtNum(p.realized)+'</td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd)"><div style="display:flex;align-items:center;gap:10px"><div style="flex:1;height:6px;border-radius:3px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:3px;background:'+barColor+';width:'+Math.min(100,rate)+'%"></div></div><span style="font:700 13px \'Inter\',\'Noto Sans TC\',sans-serif;font-variant-numeric:tabular-nums;min-width:38px;text-align:right">'+rate+'%</span></div></td>');
      var bnote='<td style="padding:var(--cellpad) 22px var(--cellpad) 16px;border-bottom:1px solid var(--bd);font-size:12.5px;line-height:1.65;color:var(--ink2)"><span>'+esc(note)+'</span>';
      if(remediation) bnote+='<div style="margin-top:4px;padding:5px 10px;border-radius:8px;background:var(--abg);color:var(--a);font-size:12px">補救：'+esc(remediation)+'</div>';
      bnote+='<div style="margin-top:4px"><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:11.5px;color:var(--acc);text-decoration:none">佐證 · 專案活動 ↗</a></div></td>';
      H.push(bnote);
      H.push('</tr>');
    });
  } else {
    H.push('<tr><td colspan="5" style="padding:28px;text-align:center;color:var(--mut);font-size:13px">本期無符合條件的效益案</td></tr>');
  }
  H.push('</tbody></table>');
  if(benHasMore){
    H.push('<button class="noprint" data-act="toggle" data-val="benShowAll" style="display:block;width:100%;border:none;border-top:1px solid var(--bd);background:var(--pan2);color:var(--acc);padding:11px;cursor:pointer;font:500 13px \'Noto Sans TC\',sans-serif">'+(state.benShowAll?"收合 ▴":"顯示全部 "+benAll.length+" 案 ▾")+'</button>');
  }
  H.push('</div>');

  // 效益異動紀錄
  H.push('<div class="section-head" style="margin-top:24px"><div><h2 style="font-size:16px">效益異動紀錄 · 變動管理</h2><p>本期 '+v.benNoteRows.length+' 筆；效益數值異動由 PM 於 OpenProject 留言登記（含「效益」關鍵字之佐證）。</p></div></div>');
  if(v.benNoteRows.length){
    H.push('<div style="display:grid;gap:8px">');
    v.benNoteRows.forEach(function(row){
      var p=row.p, n=row.n;
      H.push('<div style="display:flex;align-items:baseline;gap:14px;background:var(--pan);border:1px solid var(--bd);border-radius:11px;padding:11px 16px;flex-wrap:wrap"><span style="font:700 12.5px \'Inter\',\'Noto Sans TC\',sans-serif;font-variant-numeric:tabular-nums;color:var(--mut)">'+esc(n.at)+'</span><a href="'+esc(p.projUrl)+'" target="_blank" style="font:500 13.5px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span style="font-size:12px;color:var(--mut)">'+esc(n.user)+' 登記</span><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:12.5px;color:var(--ink2);text-decoration:none;flex:1;min-width:220px">'+esc(n.text||"—")+' ↗</a></div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:8px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無效益相關異動留言</div>');
  }
  H.push('</section>');

  // Footer
  H.push('<footer style="margin-top:56px;padding-top:20px;border-top:1px solid var(--bd);font-size:11.5px;color:var(--mut);line-height:1.9;text-align:center">本報表所有專案 / 任務 / 異動事件均可點擊連回 OpenProject 佐證。口徑：部門＝專案自訂欄位；處別＝設定檔 dept_to_division 對照；中心＝設定檔 division_to_center 對照。<br>基準完成日取自任務時程異動紀錄之最初值；補救措施 / 審批狀態目前以 journal 關鍵字偵測（正式版接自訂欄位）。</footer>');

  H.push('</div></main></div>');

  var app=document.getElementById("app");
  app.innerHTML=H.join("");
  updateNavActive();

  if(state._focus){
    state._focus=false;
    var inp=app.querySelector('[data-act="query"]');
    if(inp){ inp.focus(); var val=inp.value; inp.value=""; inp.value=val; }
  }
}

// ---------- 導覽列高亮（不重繪，避免捲動時動畫重播） ----------
function updateNavActive(){
  var cur=SECS[0];
  for(var i=0;i<SECS.length;i++){
    var el=document.getElementById(SECS[i]);
    if(el && el.getBoundingClientRect().top<=140) cur=SECS[i];
  }
  SECS.forEach(function(id){
    var a=document.getElementById("navlink-"+id);
    if(a) a.className=(id===cur)?"active":"";
  });
}

// ---------- 事件 ----------
function apply(patch){ for(var k in patch) state[k]=patch[k]; render(); }
function scrollToSec(id){
  var el=document.getElementById(id);
  if(el) window.scrollTo({ top: el.getBoundingClientRect().top+window.scrollY-118, behavior:"smooth" });
}

var app=document.getElementById("app");
app.addEventListener("click", function(e){
  var el=e.target.closest("[data-act]");
  if(!el) return;
  var act=el.getAttribute("data-act");
  if(act==="query") return;
  if(act==="mode"){ apply({mode:el.getAttribute("data-val")}); }
  else if(act==="level"){ apply({level:el.getAttribute("data-val")}); }
  else if(act==="theme"){ apply({themeOverride: effTheme()==="dark"?"light":"dark"}); }
  else if(act==="print"){ window.print(); }
  else if(act==="projst"){ apply({projSt:el.getAttribute("data-val")}); }
  else if(act==="benst"){ apply({benSt:el.getAttribute("data-val")}); }
  else if(act==="cattoggle"){ var c=el.getAttribute("data-val"); var arr=state.cats.slice(); var k=arr.indexOf(c); if(k>=0)arr.splice(k,1); else arr.push(c); apply({cats:arr}); }
  else if(act==="catclear"){ apply({cats:[]}); }
  else if(act==="clearorg"){ apply({orgFilter:null}); }
  else if(act==="toggle"){ var k=el.getAttribute("data-val"); var pt={}; pt[k]=!state[k]; apply(pt); }
  else if(act==="go"){
    e.preventDefault();
    var patch=el.getAttribute("data-patch"); patch=patch?JSON.parse(patch):{};
    apply(patch); scrollToSec(el.getAttribute("data-sec"));
  }
  else if(act==="setorg"){
    apply({orgFilter:{key:el.getAttribute("data-key"),name:el.getAttribute("data-name")}, projSt:"all", projShowAll:true});
    scrollToSec("sec-projects");
  }
});
app.addEventListener("input", function(e){
  var el=e.target.closest('[data-act="query"]');
  if(!el) return;
  state.projQuery=el.value; state._focus=true; render();
});
window.addEventListener("scroll", updateNavActive, { passive:true });
window.addEventListener("hashchange", function(){
  var id=location.hash.replace("#","");
  if(SECS.indexOf(id)>=0){ scrollToSec(id); }
});

render();
})();
</script>
</body></html>"""


# 載入中頁（瞬間回應，背景建模完成前自動重整）
_LOADING = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="2">
<title>載入中…高階治理報表</title>
<style>body{background:#0b1220;color:#e6edf6;font-family:"Segoe UI","Microsoft JhengHei",sans-serif;
display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;margin:0}
.sp{width:54px;height:54px;border:5px solid #243247;border-top-color:#3b82f6;border-radius:50%;
animation:s 1s linear infinite}@keyframes s{to{transform:rotate(360deg)}}
h1{font-size:19px;margin:24px 0 6px}.m{color:#8aa0bd;font-size:13px;max-width:460px;text-align:center;line-height:1.7}</style>
</head><body><div class="sp"></div><h1>🏛️ 正在載入治理報表…</h1>
<div class="m">首次連線 OpenProject 讀取專案 / 效益 / 時程異動紀錄，完成後會自動顯示。本頁每 2 秒自動刷新。</div>
</body></html>"""


# 設定頁（可編輯連線參數 + 中心/處/部 對照）
_SETTINGS_HTML = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>設定 · 高階治理報表</title>
<style>
:root{{--bg:#0b1220;--pan:#131c2e;--pan2:#0f1728;--bd:#243247;--tx:#e6edf6;--mut:#8aa0bd;
--g:#22c55e;--a:#f59e0b;--b:#3b82f6;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--tx);font-family:"Segoe UI","Microsoft JhengHei",sans-serif;font-size:14px}}
header{{background:linear-gradient(180deg,#0d1526,#0b1220);border-bottom:1px solid var(--bd);
padding:14px 22px;display:flex;align-items:center;gap:16px}}
header h1{{font-size:18px;margin:0}}
.sub{{color:var(--mut);font-size:12px}}
main{{padding:22px;max-width:960px;margin:0 auto}}
.okbar{{background:#12351f;border:1px solid #1f7a3a;color:#8ef0b0;padding:10px 14px;border-radius:8px;margin-bottom:16px}}
.card{{background:var(--pan);border:1px solid var(--bd);border-radius:10px;padding:18px 20px;margin-bottom:18px}}
h2{{font-size:15px;margin:0 0 14px;padding-bottom:8px;border-bottom:1px solid var(--bd)}}
label{{display:block;color:var(--mut);font-size:12px;margin:10px 0 4px}}
input{{width:100%;background:var(--pan2);color:var(--tx);border:1px solid var(--bd);border-radius:7px;
padding:8px 10px;font-size:14px}}
input:focus{{outline:none;border-color:var(--b)}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
.hint{{color:var(--mut);font-size:12px;margin:6px 0 0;line-height:1.6}}
table{{width:100%;border-collapse:collapse;margin-top:8px}}
th,td{{padding:6px 8px;text-align:left;border-bottom:1px solid var(--bd);font-size:13px}}
th{{background:var(--pan2);color:var(--mut);font-weight:600}}
.mono{{font-family:Consolas,monospace}}
.empty{{color:var(--mut);text-align:center;padding:14px}}
.actions{{display:flex;gap:10px;margin-top:8px}}
.btn{{background:var(--b);color:#fff;border:none;border-radius:8px;padding:10px 22px;cursor:pointer;font-size:14px;font-weight:600}}
.btn.sec{{background:var(--pan);color:var(--tx);border:1px solid var(--bd)}}
a{{color:#7db3ff;text-decoration:none}}
</style></head>
<body>
<header>
  <div><h1>⚙ 設定 <span class="sub">高階治理報表 v{ver}</span></h1></div>
  <div style="margin-left:auto"><a href="/">← 回報表</a></div>
</header>
<main>
{saved}
<form method="POST" action="/settings">
  <div class="card">
    <h2>連線參數</h2>
    <div class="grid2">
      <div><label>OpenProject 網址</label><input name="op_base_url" value="{base}"></div>
      <div><label>API Key（留空則不變更）</label><input name="op_api_key" type="password" placeholder="{keyph}"></div>
    </div>
    <div class="grid2">
      <div><label>監控群組 ID（逗號分隔，例 96,89,86,85）</label><input name="group_ids" value="{gids}"></div>
      <div><label>專案完成門檻（%）</label><input name="project_done_threshold" value="{thr}"></div>
    </div>
    <div class="grid2">
      <div><label>部門代碼欄位（例 customField8）</label><input name="dept_field_id" value="{deptf}"></div>
      <div><label>效益數值欄位（例 customField3）</label><input name="benf_field_id_display" value="{benf}" disabled style="opacity:.6"><input name="benefit_field_id" type="hidden" value="{benf}"></div>
    </div>
    <div class="grid2">
      <div><label>人力節省欄位（整數，例 customField2）</label><input name="manpower_field_id" value="{manpf}"></div>
      <div><label>e-project 欄位（布林，例 customField9）</label><input name="eproject_field_id" value="{eprojf}"></div>
    </div>
    <div class="grid2">
      <div><label>專案類別欄位（清單，例 customField10）</label><input name="category_field_id" value="{catf}"></div>
      <div></div>
    </div>
  </div>

  <div class="card">
    <h2>稽核關鍵字</h2>
    <div><label>補救措施關鍵字（逗號分隔）</label><input name="remediation_keywords" value="{remk}"></div>
    <div><label>審批 / 核准關鍵字（逗號分隔）</label><input name="approval_keywords" value="{appk}"></div>
  </div>

  <div class="card">
    <h2>中心 / 處 / 部 對照（共 {n_codes} 個部門代碼）</h2>
    <p class="hint">下表左欄為 OpenProject 專案上的「部門代碼」（customField8）。請填入該代碼所屬的
    <b>處</b> 與 <b>中心</b> 名稱，報表即會依三層彙總。初值為系統依代碼前綴自動推測，請依實際組織修改。
    多個代碼可對到同一個處；多個處可對到同一個中心。</p>
    <table><thead><tr><th>部門代碼（部）</th><th>處</th><th>中心</th></tr></thead>
    <tbody>{rows}</tbody></table>
  </div>

  <div class="actions">
    <button class="btn" type="submit">儲存並重新整理報表</button>
    <a class="btn sec" href="/">取消</a>
  </div>
</form>
</main>
</body></html>"""

_bg = {"thread": None}


def model_ready():
    return _model_cache.get("data") is not None


def _ensure_background_build():
    """確保背景建模執行中（不阻塞 HTTP 回應，讓視窗瞬間開啟）。"""
    t = _bg.get("thread")
    if t is not None and t.is_alive():
        return
    th = threading.Thread(target=lambda: build_model(force=True), daemon=True)
    _bg["thread"] = th
    th.start()


# ---------------------------------------------------------------------------
# 設定頁（中心 / 處 / 部 對照 + 連線參數）
# ---------------------------------------------------------------------------

def _distinct_dept_codes():
    """取得目前 OpenProject 專案上出現過的所有部門代碼（customField8），加上設定檔已列出的代碼。"""
    dept_field = config_mgr.get_dept_field_id()
    codes = set()
    try:
        for p in op_api.get_projects():
            v = (p.get("custom_fields") or {}).get(dept_field)
            if v not in (None, ""):
                codes.add(str(v))
    except Exception as e:  # noqa
        print("[settings] 取得部門代碼失敗: {}".format(e), file=sys.stderr)
    # 併入設定檔中已存在的對照 key（即使目前無專案使用）
    codes.update(config_mgr.get_dept_to_division().keys())
    return sorted(codes)


def _guess_division(code):
    return code[:4] if len(code) >= 4 else code


def _guess_center(code):
    return code[:2] if len(code) >= 2 else code


def render_settings(saved=False):
    cfg = config_mgr.load_all_config()
    dept_to_div = config_mgr.get_dept_to_division()
    div_to_center = config_mgr.get_division_to_center()
    codes = _distinct_dept_codes()

    def val(k, d=""):
        v = cfg.get(k, d)
        return esc(v if v is not None else "")

    has_key = bool(str(cfg.get("op_api_key", "")).strip())
    key_ph = "●●●●●●（已設定，留空表示不變更）" if has_key else "（尚未設定 API Key）"

    # 對照表列
    rows = []
    for i, code in enumerate(codes):
        cur_div = dept_to_div.get(code) or _guess_division(code)
        cur_cen = div_to_center.get(cur_div) or _guess_center(code)
        rows.append(
            '<tr><td class="mono">{code}</td>'
            '<td><input type="hidden" name="code_{i}" value="{code}">'
            '<input name="division_{i}" value="{div}" placeholder="處名"></td>'
            '<td><input name="center_{i}" value="{cen}" placeholder="中心名"></td></tr>'.format(
                i=i, code=esc(code), div=esc(cur_div), cen=esc(cur_cen)))
    if not rows:
        rows.append('<tr><td colspan="3" class="empty">尚未取得部門代碼（請先確認連線；資料載入後重整本頁）</td></tr>')

    saved_note = '<div class="okbar">✔ 設定已儲存，報表資料已重新整理。</div>' if saved else ''

    return _SETTINGS_HTML.format(
        ver=VERSION,
        saved=saved_note,
        base=val("op_base_url"),
        keyph=esc(key_ph),
        gids=val("group_ids"),
        deptf=val("dept_field_id"),
        benf=val("benefit_field_id"),
        manpf=val("manpower_field_id"),
        eprojf=val("eproject_field_id"),
        catf=val("category_field_id"),
        thr=val("project_done_threshold"),
        remk=val("remediation_keywords"),
        appk=val("approval_keywords"),
        n_codes=len(codes),
        rows="".join(rows),
    )


def _to_float(s, default):
    try:
        return float(str(s).strip())
    except (ValueError, TypeError):
        return default


def _apply_settings(form):
    """將設定頁表單寫回 config.json。"""
    def g(k, d=""):
        v = form.get(k, [d])
        return (v[0] if v else d)

    updates = {
        "op_base_url": g("op_base_url").strip(),
        "group_ids": g("group_ids").strip(),
        "dept_field_id": g("dept_field_id").strip() or "customField8",
        "benefit_field_id": g("benefit_field_id").strip(),
        "manpower_field_id": g("manpower_field_id").strip(),
        "eproject_field_id": g("eproject_field_id").strip(),
        "category_field_id": g("category_field_id").strip(),
        "project_done_threshold": _to_float(g("project_done_threshold"), 80.0),
        "remediation_keywords": g("remediation_keywords").strip(),
        "approval_keywords": g("approval_keywords").strip(),
    }
    # API Key：僅在使用者填入新值時才更新（留空 = 不變更）
    newkey = g("op_api_key").strip()
    if newkey:
        updates["op_api_key"] = newkey

    # 部門代碼 → 處 → 中心 對照
    dept_to_div = {}
    div_to_center = {}
    i = 0
    while ("code_{}".format(i)) in form:
        code = g("code_{}".format(i)).strip()
        div = g("division_{}".format(i)).strip()
        cen = g("center_{}".format(i)).strip()
        if code and div:
            dept_to_div[code] = div
            if cen:
                div_to_center[div] = cen
        i += 1
    updates["dept_to_division"] = dept_to_div
    updates["division_to_center"] = div_to_center

    config_mgr.save_config(updates)


# ---------------------------------------------------------------------------
# HTTP 伺服器
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/refresh":
            _model_cache["data"] = None      # 清快取 → 首頁先顯示載入中
            _ensure_background_build()
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if path == "/settings":
            saved = "saved=1" in (self.path.split("?", 1)[1] if "?" in self.path else "")
            try:
                self._send(render_settings(saved=saved))
            except Exception as e:  # noqa
                import traceback
                traceback.print_exc()
                self._send("<pre>Settings error: {}</pre>".format(esc(e)), code=500)
            return
        if path in ("/", "/index.html"):
            if not model_ready():
                _ensure_background_build()
                self._send(_LOADING)
                return
            try:
                self._send(render_page())
            except Exception as e:  # noqa
                import traceback
                traceback.print_exc()
                self._send("<pre>Render error: {}</pre>".format(esc(e)), code=500)
            return
        self._send("<h1>404</h1>", code=404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/settings":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
                from urllib.parse import parse_qs
                form = parse_qs(raw, keep_blank_values=True)
                _apply_settings(form)
                _model_cache["data"] = None      # 設定變更 → 清快取重建
                _ensure_background_build()
                self.send_response(302)
                self.send_header("Location", "/settings?saved=1")
                self.end_headers()
            except Exception as e:  # noqa
                import traceback
                traceback.print_exc()
                self._send("<pre>Save error: {}</pre>".format(esc(e)), code=500)
            return
        self._send("<h1>404</h1>", code=404)

    def log_message(self, *a):
        pass


def main():
    print("=" * 56)
    print("  🏛️  高階治理報表  v{}".format(VERSION))
    print("  純 Python — 各處/各部 · 年/月/週 · 佐證連 OpenProject")
    print("=" * 56)
    print("\n  網址：http://localhost:{}".format(SERVER_PORT))
    print("  按 Ctrl+C 停止\n")
    # 立即開始背景建模（不等資料）並快速開啟瀏覽器→視窗 <1s 就出現載入中畫面
    _ensure_background_build()
    try:
        threading.Timer(0.3, lambda: webbrowser.open(
            "http://localhost:{}".format(SERVER_PORT))).start()
    except Exception:
        pass
    # ThreadingHTTPServer：每個請求獨立執行緒，避免建模期間單執行緒被大量並發請求
    # （瀏覽器 2 秒自動重整 + 多個分頁）塞爆 accept backlog 而卡住不回應。
    srv = ThreadingHTTPServer(("0.0.0.0", SERVER_PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已停止。")
        srv.server_close()


if __name__ == "__main__":
    main()
