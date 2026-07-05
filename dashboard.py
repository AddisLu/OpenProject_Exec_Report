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
from http.server import BaseHTTPRequestHandler, HTTPServer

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
        dept_to_div = config_mgr.get_dept_to_division()
        div_to_center = config_mgr.get_division_to_center()
        remediation_kw = config_mgr.get_remediation_keywords()
        approval_kw = config_mgr.get_approval_keywords()

        member_ids = op_api.get_members_for_groups(config_mgr.get_group_ids())
        all_wps = op_api.get_work_packages()
        team_wps = _get_team_tasks(all_wps, member_ids)
        projects = op_api.get_projects()
        proj_by_id = {p.get("id"): p for p in projects}

        # 依專案分組 team 任務
        grouped = {}
        for wp in team_wps:
            grouped.setdefault(wp.get("project_id"), []).append(wp)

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
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@400;500;700&family=Noto+Serif+TC:wght@600;700;900&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;font-family:"Noto Sans TC","Microsoft JhengHei",sans-serif;background:var(--bg);color:var(--ink);transition:background .35s,color .35s}
body[data-theme="dark"]{
  --bg:#0a0e15;--bg2:#0c1120;--pan:#101624;--pan2:#0d1320;--glass:rgba(13,18,32,.82);
  --bd:rgba(148,163,190,.13);--bd2:rgba(148,163,190,.26);
  --ink:#e9eef6;--ink2:#c3cddf;--mut:#8494ab;
  --g:oklch(74% 0.15 158);--gbg:oklch(74% 0.15 158 / .13);
  --a:oklch(80% 0.13 82);--abg:oklch(80% 0.13 82 / .14);
  --r:oklch(68% 0.17 24);--rbg:oklch(68% 0.17 24 / .14);
  --acc:oklch(74% 0.11 250);--accbg:oklch(74% 0.11 250 / .13);
  --track:rgba(148,163,190,.15);
  --shadow:0 14px 40px rgba(0,0,0,.4);--shadow-s:0 2px 10px rgba(0,0,0,.28);
}
body[data-theme="light"]{
  --bg:#f3f1ec;--bg2:#eeece6;--pan:#ffffff;--pan2:#faf9f6;--glass:rgba(243,241,236,.85);
  --bd:rgba(28,32,44,.1);--bd2:rgba(28,32,44,.2);
  --ink:#1a1e28;--ink2:#3c4354;--mut:#707a8c;
  --g:oklch(55% 0.14 158);--gbg:oklch(55% 0.14 158 / .1);
  --a:oklch(62% 0.13 75);--abg:oklch(62% 0.13 75 / .12);
  --r:oklch(54% 0.18 24);--rbg:oklch(54% 0.18 24 / .1);
  --acc:oklch(52% 0.13 255);--accbg:oklch(52% 0.13 255 / .1);
  --track:rgba(28,32,44,.09);
  --shadow:0 14px 40px rgba(24,28,40,.1);--shadow-s:0 2px 10px rgba(24,28,40,.07);
}
body{--cellpad:11px}
body[data-density="compact"]{--cellpad:6px}
@keyframes riseIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes growBar{from{transform:scaleY(0)}to{transform:scaleY(1)}}
a{color:inherit}
button{font-family:inherit}
input{font-family:inherit}
@media print{ .noprint{display:none !important} body{--bg:#fff} main{padding-top:24px !important} }
</style></head>
<body data-theme="dark" data-density="comfortable">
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
  projQuery:"", projShowAll:false, benShowAll:false, benSt:"all", orgFilter:null, _focus:false };
var SECS=["sec-overview","sec-projects","sec-sched","sec-new","sec-benefit"];
function effTheme(){ return state.themeOverride || "dark"; }

// ---------- 渲染 ----------
function seg(list,cur){
  return list.map(function(it){
    var on=cur===it[0];
    return { val:it[0], label:it[1], bg:on?"var(--ink)":"transparent",
      fg:on?"var(--bg)":"var(--ink2)", sh:on?"var(--shadow-s)":"none" };
  });
}

function render(){
  var dark=effTheme()==="dark";
  document.body.dataset.theme=effTheme();

  var v=computeView(state.mode);
  var C=2*Math.PI*54;
  var okRate=pct(v.projOk.length,v.inScope.length);
  var benRate=pct(v.benHit.length,v.benScope.length);
  function dash(r){ return (Math.max(0,Math.min(100,r))/100*C).toFixed(1)+" "+C.toFixed(1); }

  var orgF=state.orgFilter;
  function orgMatch(p){ return !orgF || p[orgF.key]===orgF.name; }

  // 各層級卡
  var lvlCards=overviewAgg(v.all,state.level);

  // 月度效益：目標 vs 已實現（完工月認列）
  var realizedByMonth=new Array(12).fill(0);
  PROJECTS.forEach(function(p){
    if(p.done && p.compDate && p.compDate.indexOf(String(CUR_YEAR))===0){
      realizedByMonth[parseInt(p.compDate.slice(5,7),10)-1]+=p.benefit;
    }
  });
  var maxV=Math.max.apply(null,BT.concat(realizedByMonth).concat([1]));
  var monthBars=BT.map(function(t,i){
    return {
      label:(i+1)+"月",
      tH:Math.max(2,Math.round(t/maxV*100))+"%",
      rH:Math.max(realizedByMonth[i]?2:0,Math.round(realizedByMonth[i]/maxV*100))+"%",
      tip:(i+1)+" 月 目標 $"+fmtNum(t)+"｜已實現 $"+fmtNum(realizedByMonth[i]),
      lblColor:i===CUR_MONTH?"var(--ink)":"var(--mut)",
      lblWeight:i===CUR_MONTH?"700":"400",
    };
  });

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

  // Header
  var modeTabs=seg([["year","年"],["month","月"],["week","週"]],state.mode);
  H.push('<header class="noprint" style="position:fixed;top:0;left:0;right:0;z-index:30;display:flex;align-items:center;gap:14px 20px;padding:0 28px;height:60px;background:var(--glass);backdrop-filter:blur(14px);border-bottom:1px solid var(--bd)">');
  H.push('<div style="display:flex;align-items:center;gap:12px">');
  H.push('<div style="width:34px;height:34px;border-radius:9px;background:var(--ink);color:var(--bg);display:grid;place-items:center;font:900 17px \'Noto Serif TC\',serif">治</div>');
  H.push('<div><div style="font:700 15.5px/1.2 \'Noto Sans TC\',sans-serif;letter-spacing:.02em">高階治理報表</div><div style="font-size:11px;color:var(--mut);letter-spacing:.04em">中心 · 處 · 部 ｜ 佐證連結 OpenProject</div></div>');
  H.push('</div>');
  H.push('<div style="display:flex;align-items:center;gap:10px;margin-left:auto">');
  H.push('<div style="display:flex;background:var(--pan2);border:1px solid var(--bd);border-radius:10px;padding:3px">');
  modeTabs.forEach(function(t){
    H.push('<button data-act="mode" data-val="'+t.val+'" style="border:none;cursor:pointer;padding:6px 16px;border-radius:8px;font:500 13px \'Noto Sans TC\',sans-serif;background:'+t.bg+';color:'+t.fg+';box-shadow:'+t.sh+';transition:all .18s">'+t.label+'</button>');
  });
  H.push('</div>');
  H.push('<button data-act="theme" title="切換深/淺色" style="width:36px;height:36px;border-radius:10px;border:1px solid var(--bd);background:var(--pan2);color:var(--ink2);cursor:pointer;font-size:15px">'+(dark?"☀":"☾")+'</button>');
  H.push('<a href="/settings" style="height:36px;display:inline-flex;align-items:center;padding:0 14px;border-radius:10px;border:1px solid var(--bd);background:var(--pan2);color:var(--ink2);text-decoration:none;font:500 13px \'Noto Sans TC\',sans-serif">⚙ 設定</a>');
  H.push('<a href="/refresh" style="height:36px;display:inline-flex;align-items:center;padding:0 14px;border-radius:10px;border:1px solid var(--bd);background:var(--pan2);color:var(--ink2);text-decoration:none;font:500 13px \'Noto Sans TC\',sans-serif">↻ 重新整理</a>');
  H.push('<button data-act="print" style="height:36px;padding:0 14px;border-radius:10px;border:1px solid var(--bd);background:var(--pan2);color:var(--ink2);cursor:pointer;font:500 13px \'Noto Sans TC\',sans-serif">列印 / PDF</button>');
  H.push('</div></header>');

  // Nav
  var navDefs=[["sec-overview","總覽",""],["sec-projects","專案",v.inScope.length],
    ["sec-sched","時程異動",v.schedRows.length],["sec-new","新增專案",v.newProjs.length],
    ["sec-benefit","效益",v.benScope.length]];
  H.push('<nav class="noprint" style="position:fixed;top:61px;left:0;right:0;z-index:29;display:flex;align-items:center;gap:4px;padding:0 24px;height:46px;background:var(--glass);backdrop-filter:blur(14px);border-bottom:1px solid var(--bd)">');
  navDefs.forEach(function(n){
    var cnt=n[2]===""?"":String(n[2]);
    H.push('<a id="navlink-'+n[0]+'" href="#'+n[0]+'" style="padding:7px 15px;border-radius:20px;font:500 13px \'Noto Sans TC\',sans-serif;color:var(--ink2);background:transparent;text-decoration:none;transition:all .18s">'+n[1]+'<span id="navcnt-'+n[0]+'" style="margin-left:6px;font-size:11px;color:var(--mut)">'+cnt+'</span></a>');
  });
  H.push('<div style="margin-left:auto;font-size:12px;color:var(--mut);font-variant-numeric:tabular-nums">'+esc(v.window.label)+'</div>');
  H.push('</nav>');

  // Main
  H.push('<main style="max-width:1320px;margin:0 auto;padding:138px 28px 80px">');

  // 狀態橫幅（demo / err）
  if(DATA.demo){
    H.push('<div class="noprint" style="background:var(--abg);border:1px solid var(--a);color:var(--a);border-radius:12px;padding:12px 16px;margin-bottom:16px;font-size:13px">⚠ 目前為 <b>DEMO 模式</b>（未連上 OpenProject 或使用範例網址）。於設定填入正式 URL / API Key 後即帶入真實資料。</div>');
  }
  if(DATA.err){
    H.push('<div class="noprint" style="background:var(--rbg);border:1px solid var(--r);color:var(--r);border-radius:12px;padding:12px 16px;margin-bottom:16px;font-size:13px">資料讀取發生問題：'+esc(DATA.err)+'（顯示現有快取 / 部分資料）</div>');
  }

  // ===== 總覽 =====
  H.push('<section id="sec-overview" style="scroll-margin-top:122px;animation:riseIn .5s ease both">');
  H.push('<div style="display:flex;align-items:baseline;gap:14px;margin:6px 0 18px">');
  H.push('<h1 style="margin:0;font:900 30px/1.15 \'Noto Serif TC\',serif;letter-spacing:.01em">'+esc(v.window.label)+'<span style="font:600 18px \'Noto Serif TC\',serif;color:var(--mut)">　執行摘要</span></h1>');
  H.push('<div style="font-size:12px;color:var(--mut);margin-left:auto">產表 '+esc(DATA.generated)+' ｜ 來源 '+esc(BASE||"（未設定）")+' ｜ v'+esc(DATA.version)+'</div>');
  H.push('</div>');

  H.push('<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px">');
  // 專案如期 donut
  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;padding:22px 24px;box-shadow:var(--shadow-s);display:flex;align-items:center;gap:22px">');
  H.push('<div data-act="go" data-sec="sec-projects" data-patch=\'{"projSt":"bad"}\' title="點擊查看未如期專案" style="position:relative;width:128px;height:128px;flex:none;cursor:pointer">');
  H.push('<svg width="128" height="128" viewBox="0 0 128 128" style="display:block"><circle cx="64" cy="64" r="54" fill="none" stroke="var(--track)" stroke-width="11"></circle><circle cx="64" cy="64" r="54" fill="none" stroke="var(--g)" stroke-width="11" stroke-linecap="round" transform="rotate(-90 64 64)" stroke-dasharray="'+dash(okRate)+'" style="transition:stroke-dasharray .9s cubic-bezier(.2,.8,.2,1)"></circle></svg>');
  H.push('<div style="position:absolute;inset:0;display:grid;place-content:center;text-align:center"><div style="font:700 26px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums">'+Math.round(okRate)+'%</div><div style="font-size:10.5px;color:var(--mut)">如期完成率</div></div>');
  H.push('</div>');
  H.push('<div style="display:grid;gap:9px;flex:1">');
  H.push('<div style="font:500 13px \'Noto Sans TC\',sans-serif;color:var(--mut)">本期應完成專案 <span style="font:700 15px \'Noto Serif TC\',serif;color:var(--ink)">'+v.inScope.length+'</span> 個</div>');
  var heroStates=[
    { label:"如期完成", cnt:v.projOk.length, color:"var(--g)", patch:'{"projSt":"ok"}' },
    { label:"未如期 / 逾期", cnt:v.projBad.length, color:"var(--r)", patch:'{"projSt":"bad"}' },
    { label:"暫停待命", cnt:v.projPaused.length, color:"var(--a)", patch:'{"projSt":"paused"}' },
  ];
  heroStates.forEach(function(h){
    H.push('<button data-act="go" data-sec="sec-projects" data-patch=\''+h.patch+'\' style="display:flex;align-items:center;gap:9px;background:none;border:none;padding:2px 0;cursor:pointer;text-align:left;font-family:\'Noto Sans TC\',sans-serif"><span style="width:9px;height:9px;border-radius:3px;background:'+h.color+';flex:none"></span><span style="font-size:13px;color:var(--ink2);flex:1;white-space:nowrap">'+h.label+'</span><span style="font:700 15px \'Noto Serif TC\',serif;color:var(--ink)">'+h.cnt+'</span></button>');
  });
  H.push('</div></div>');

  // 效益 donut
  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;padding:22px 24px;box-shadow:var(--shadow-s);display:flex;align-items:center;gap:22px">');
  H.push('<div data-act="go" data-sec="sec-benefit" data-patch=\'{"benSt":"bad"}\' title="點擊查看未達標效益" style="position:relative;width:128px;height:128px;flex:none;cursor:pointer">');
  H.push('<svg width="128" height="128" viewBox="0 0 128 128" style="display:block"><circle cx="64" cy="64" r="54" fill="none" stroke="var(--track)" stroke-width="11"></circle><circle cx="64" cy="64" r="54" fill="none" stroke="var(--acc)" stroke-width="11" stroke-linecap="round" transform="rotate(-90 64 64)" stroke-dasharray="'+dash(benRate)+'" style="transition:stroke-dasharray .9s cubic-bezier(.2,.8,.2,1)"></circle></svg>');
  H.push('<div style="position:absolute;inset:0;display:grid;place-content:center;text-align:center"><div style="font:700 26px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums">'+Math.round(benRate)+'%</div><div style="font-size:10.5px;color:var(--mut)">效益達標率</div></div>');
  H.push('</div>');
  H.push('<div style="display:grid;gap:10px;flex:1">');
  H.push('<div><div style="font-size:12px;color:var(--mut)">本期承諾效益</div><div style="font:700 22px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums">$ '+fmtNum(benPromisedT)+'</div></div>');
  H.push('<div><div style="font-size:12px;color:var(--mut)">已實現（含進度折算）</div><div style="font:700 22px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;color:var(--acc)">$ '+fmtNum(benRealizedT)+'</div></div>');
  H.push('<div style="display:flex;gap:8px">');
  H.push('<button data-act="go" data-sec="sec-benefit" data-patch=\'{"benSt":"ok"}\' style="border:1px solid transparent;background:var(--gbg);color:var(--g);border-radius:20px;padding:5px 13px;cursor:pointer;font:700 12px \'Noto Sans TC\',sans-serif">達標 '+v.benHit.length+'</button>');
  H.push('<button data-act="go" data-sec="sec-benefit" data-patch=\'{"benSt":"bad"}\' style="border:1px solid transparent;background:var(--rbg);color:var(--r);border-radius:20px;padding:5px 13px;cursor:pointer;font:700 12px \'Noto Sans TC\',sans-serif">未達標 '+v.benMiss.length+'</button>');
  H.push('</div></div></div>');

  // 待關注
  var alerts=[];
  if(v.projBad.length) alerts.push({label:"專案未如期 / 逾期",cnt:v.projBad.length,color:"var(--r)",bg:"var(--rbg)",sec:"sec-projects",patch:'{"projSt":"bad"}'});
  if(v.benMiss.length) alerts.push({label:"效益未達標",cnt:v.benMiss.length,color:"var(--r)",bg:"var(--rbg)",sec:"sec-benefit",patch:'{"benSt":"bad"}'});
  if(v.projPaused.length) alerts.push({label:"專案暫停待命",cnt:v.projPaused.length,color:"var(--a)",bg:"var(--abg)",sec:"sec-projects",patch:'{"projSt":"paused"}'});
  if(v.schedRows.length) alerts.push({label:"時程異動",cnt:v.schedRows.length,color:"var(--a)",bg:"var(--abg)",sec:"sec-sched",patch:'{}'});
  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;padding:20px 22px;box-shadow:var(--shadow-s)">');
  H.push('<div style="font:700 13px \'Noto Sans TC\',sans-serif;letter-spacing:.08em;color:var(--mut);margin-bottom:12px">本期待關注</div>');
  if(alerts.length){
    H.push('<div style="display:grid;gap:8px">');
    alerts.forEach(function(al){
      H.push('<button data-act="go" data-sec="'+al.sec+'" data-patch=\''+al.patch+'\' style="display:flex;align-items:center;gap:10px;width:100%;text-align:left;background:'+al.bg+';border:1px solid transparent;border-radius:10px;padding:9px 13px;cursor:pointer;font-family:\'Noto Sans TC\',sans-serif"><span style="width:8px;height:8px;border-radius:50%;background:'+al.color+';flex:none"></span><span style="font-size:13px;color:var(--ink)">'+al.label+'</span><span style="margin-left:auto;font:700 17px \'Noto Serif TC\',serif;color:'+al.color+'">'+al.cnt+'</span></button>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="display:grid;place-items:center;gap:8px;padding:18px 0;color:var(--g)"><div style="font:700 20px \'Noto Serif TC\',serif">全數如期 · 效益達標</div><div style="font-size:12px;color:var(--mut)">本期無紅燈項目</div></div>');
  }
  H.push('</div>');
  H.push('</div>'); // grid

  // 各層級總覽卡
  var lvlTabs=seg([["center","中心"],["division","處"],["dept","部"]],state.level);
  H.push('<div style="display:flex;align-items:center;gap:12px;margin:26px 0 12px">');
  H.push('<h2 style="margin:0;font:700 17px \'Noto Serif TC\',serif">各層級表現</h2>');
  H.push('<div class="noprint" style="display:flex;background:var(--pan2);border:1px solid var(--bd);border-radius:9px;padding:2px">');
  lvlTabs.forEach(function(t){
    H.push('<button data-act="level" data-val="'+t.val+'" style="border:none;cursor:pointer;padding:5px 14px;border-radius:7px;font:500 12.5px \'Noto Sans TC\',sans-serif;background:'+t.bg+';color:'+t.fg+';transition:all .18s">'+t.label+'</button>');
  });
  H.push('</div>');
  H.push('<div style="font-size:12px;color:var(--mut)">全部監控專案 '+v.all.length+' 個</div>');
  H.push('</div>');
  H.push('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px">');
  if(lvlCards.length){
    lvlCards.forEach(function(c){
      H.push('<div data-act="setorg" data-key="'+esc(state.level)+'" data-name="'+esc(c.name)+'" title="點擊篩選此單位的專案清單" style="background:var(--pan);border:1px solid var(--bd);border-radius:13px;padding:16px 18px;box-shadow:var(--shadow-s);cursor:pointer;transition:border-color .15s,transform .15s">');
      H.push('<div style="display:flex;align-items:baseline;gap:8px;margin-bottom:10px"><span style="font:700 15px \'Noto Serif TC\',serif">'+esc(c.name)+'</span><span style="font-size:11.5px;color:var(--mut)">'+c.subs+' '+c.subWord+'</span><span style="margin-left:auto;font-size:11px;color:var(--acc)">篩選 →</span></div>');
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
  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;padding:20px 24px;box-shadow:var(--shadow-s)">');
  H.push('<div style="display:flex;align-items:baseline;gap:14px;margin-bottom:16px"><h2 style="margin:0;font:700 17px \'Noto Serif TC\',serif">'+CUR_YEAR+' 月度效益 · 目標 vs 已實現</h2><div style="display:flex;gap:14px;margin-left:auto;font-size:12px;color:var(--mut)"><span style="display:inline-flex;align-items:center;gap:6px"><span style="width:10px;height:10px;border-radius:3px;background:var(--track);border:1px solid var(--bd2)"></span>目標</span><span style="display:inline-flex;align-items:center;gap:6px"><span style="width:10px;height:10px;border-radius:3px;background:var(--acc)"></span>已實現</span></div></div>');
  H.push('<div style="display:grid;grid-template-columns:repeat(12,1fr);gap:10px;align-items:end;height:150px">');
  monthBars.forEach(function(m){
    H.push('<div style="display:grid;gap:0;align-content:end;height:150px;position:relative" title="'+esc(m.tip)+'"><div style="position:absolute;inset:auto 0 0 0;display:flex;gap:3px;align-items:end;height:100%"><div style="flex:1;background:var(--track);border:1px solid var(--bd);border-radius:4px 4px 0 0;height:'+m.tH+';transform-origin:bottom;animation:growBar .7s ease both"></div><div style="flex:1;background:var(--acc);border-radius:4px 4px 0 0;height:'+m.rH+';transform-origin:bottom;animation:growBar .7s .15s ease both"></div></div></div>');
  });
  H.push('</div>');
  H.push('<div style="display:grid;grid-template-columns:repeat(12,1fr);gap:10px;margin-top:8px">');
  monthBars.forEach(function(m){
    H.push('<div style="text-align:center;font-size:11px;color:'+m.lblColor+';font-weight:'+m.lblWeight+'">'+m.label+'</div>');
  });
  H.push('</div></div>');

  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;padding:20px 24px;box-shadow:var(--shadow-s)">');
  H.push('<h2 style="margin:0 0 14px;font:700 17px \'Noto Serif TC\',serif">各處如期表現</h2>');
  H.push('<div style="display:grid;gap:14px">');
  divBars.forEach(function(d){
    H.push('<div data-act="setorg" data-key="division" data-name="'+esc(d.name)+'" title="點擊篩選此處的專案清單" style="cursor:pointer;border-radius:8px;padding:4px 6px;margin:-4px -6px;transition:background .15s"><div style="display:flex;justify-content:space-between;font-size:13px;margin-bottom:5px"><span style="font-weight:500">'+esc(d.name)+'</span><span style="color:var(--mut)">'+d.ontime+'/'+d.n+' 案如期 · <b style="color:var(--ink)">'+d.rate+'%</b></span></div><div style="height:8px;border-radius:4px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:4px;background:'+d.color+';width:'+d.w+';transition:width .8s ease"></div></div></div>');
  });
  H.push('</div>');
  H.push('<div style="margin-top:18px;padding-top:14px;border-top:1px solid var(--bd);font-size:12px;color:var(--mut);line-height:1.7">部門＝專案自訂欄位；處別 / 中心依設定檔對照彙總。每一數字皆可回溯 OpenProject 佐證。</div>');
  H.push('</div></div>');
  H.push('</section>');

  // ===== 專案清單 =====
  H.push('<section id="sec-projects" style="scroll-margin-top:122px;margin-top:44px">');
  H.push('<div style="display:flex;align-items:center;gap:14px;margin-bottom:14px;flex-wrap:wrap">');
  H.push('<h2 style="margin:0;font:700 21px \'Noto Serif TC\',serif">專案如期狀態</h2>');
  var projFilterDefs=[["all","全部",v.inScope.length],["ok","如期完成",v.projOk.length],["bad","未如期 / 逾期",v.projBad.length],["paused","暫停中",v.projPaused.length]];
  H.push('<div class="noprint" style="display:flex;gap:6px">');
  projFilterDefs.forEach(function(f){
    var st=f[0], on=state.projSt===st;
    var col=st==="ok"?"var(--g)":st==="bad"?"var(--r)":st==="paused"?"var(--a)":"var(--ink)";
    var bg=on?(st==="ok"?"var(--gbg)":st==="bad"?"var(--rbg)":st==="paused"?"var(--abg)":"var(--accbg)"):"var(--pan)";
    var fg=on?col:"var(--ink2)", bd=on?col:"var(--bd)";
    H.push('<button data-act="projst" data-val="'+st+'" style="border:1px solid '+bd+';background:'+bg+';color:'+fg+';border-radius:20px;padding:6px 15px;cursor:pointer;font:500 12.5px \'Noto Sans TC\',sans-serif;transition:all .15s">'+f[1]+' '+f[2]+'</button>');
  });
  H.push('</div>');
  if(orgF){
    var lvlName={center:"中心",division:"處",dept:"部"}[orgF.key];
    H.push('<button data-act="clearorg" title="清除單位篩選" style="display:inline-flex;align-items:center;gap:7px;border:1px solid var(--acc);background:var(--accbg);color:var(--acc);border-radius:20px;padding:6px 14px;cursor:pointer;font:700 12.5px \'Noto Sans TC\',sans-serif">📌 '+esc(lvlName+"："+orgF.name)+' <span style="font-size:13px">✕</span></button>');
  }
  H.push('<input class="noprint" data-act="query" value="'+esc(state.projQuery)+'" placeholder="搜尋專案 / 部門…" style="margin-left:auto;width:200px;background:var(--pan);color:var(--ink);border:1px solid var(--bd);border-radius:20px;padding:7px 15px;font:400 12.5px \'Noto Sans TC\',sans-serif;outline:none">');
  H.push('<div style="font-size:12px;color:var(--mut)">完成日落在 '+esc(v.window.label)+' 者</div>');
  H.push('</div>');

  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;overflow:hidden;box-shadow:var(--shadow-s)">');
  H.push('<table style="width:100%;border-collapse:collapse"><thead><tr>');
  var thBase='text-align:left;font:700 11.5px \'Noto Sans TC\',sans-serif;letter-spacing:.07em;color:var(--mut);border-bottom:1px solid var(--bd);background:var(--pan2)';
  H.push('<th style="padding:12px 16px 12px 22px;'+thBase+'">專案 / 歸屬</th>');
  H.push('<th style="padding:12px 16px;'+thBase+';width:170px">完成度</th>');
  H.push('<th style="padding:12px 16px;'+thBase+';width:190px">基準 → 目前完成日</th>');
  H.push('<th style="padding:12px 16px;'+thBase+';width:110px">狀態</th>');
  H.push('<th style="padding:12px 22px 12px 16px;'+thBase+'">說明 / 補救措施 / 佐證</th>');
  H.push('</tr></thead><tbody>');
  if(visible.length){
    visible.forEach(function(p){
      var pill="進行中",pillBg="var(--accbg)",pillFg="var(--acc)",edge="transparent";
      if(p.done && p.onTimeCur){ pill="已如期完成"; pillBg="var(--gbg)"; pillFg="var(--g)"; }
      else if(p.done){ pill="逾期後完成"; pillBg="var(--rbg)"; pillFg="var(--r)"; edge="var(--r)"; }
      else if(p.overdueOpen){ pill="逾期 "+p.overdueDays+" 天"; pillBg="var(--rbg)"; pillFg="var(--r)"; edge="var(--r)"; }
      else if(p.isPaused){ pill="暫停中"; pillBg="var(--abg)"; pillFg="var(--a)"; edge="var(--a)"; }
      else if(p.noTargetDue){ pill="未設完成日"; pillBg="var(--abg)"; pillFg="var(--a)"; edge="var(--a)"; }
      var moved=p.baselineDue && p.currentDue && p.baselineDue!==p.currentDue;
      var note=p.latestNote||"—";
      if(p.overdueOpen && !p.latestNote) note="（尚無說明留言）";
      if(p.noTargetDue) note="未完成任務皆未填到期日，請 PM 補上。"+(p.latestNote||"");
      var compPct=Math.round(p.completion*100)+"%";
      var barColor=p.done?"var(--g)":p.overdueOpen?"var(--r)":"var(--acc)";
      var dueTxt=p.noTargetDue?"未設定":(moved?ISO(p.baseD)+" → "+ISO(p.dueD):ISO(p.dueD));
      var dueSub=p.done?"實際完成 "+ISO(p.compD):moved?"時程曾異動，見異動紀錄":p.noTargetDue?"請 PM 補上目標日":"目標完成日";
      var dueSubColor=(moved && !p.done)?"var(--a)":"var(--mut)";
      var remediation=p.done?"":p.remediation;

      H.push('<tr style="border-left:3px solid '+edge+'">');
      H.push('<td style="padding:var(--cellpad) 16px var(--cellpad) 22px;border-bottom:1px solid var(--bd);vertical-align:top"><a href="'+esc(p.wpUrl)+'" target="_blank" style="font:500 14px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><div style="font-size:11.5px;color:var(--mut);margin-top:3px;font-variant-numeric:tabular-nums">'+esc(p.center+" / "+p.division+" / "+p.dept)+'</div></td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);vertical-align:top"><div style="display:flex;align-items:center;gap:10px"><div style="flex:1;height:6px;border-radius:3px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:3px;background:'+barColor+';width:'+compPct+'"></div></div><span style="font:700 13px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;min-width:38px;text-align:right">'+compPct+'</span></div><div style="font-size:11.5px;color:var(--mut);margin-top:3px">'+p.closed+' / '+p.total+' 項任務結案</div></td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);vertical-align:top;font-variant-numeric:tabular-nums"><div style="font-size:13px">'+esc(dueTxt)+'</div><div style="font-size:11.5px;color:'+dueSubColor+';margin-top:3px">'+esc(dueSub)+'</div></td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);vertical-align:top"><span style="display:inline-block;padding:4px 11px;border-radius:20px;font:700 12px \'Noto Sans TC\',sans-serif;background:'+pillBg+';color:'+pillFg+';white-space:nowrap">'+esc(pill)+'</span></td>');
      var noteCell='<td style="padding:var(--cellpad) 22px var(--cellpad) 16px;border-bottom:1px solid var(--bd);vertical-align:top;font-size:12.5px;line-height:1.65;color:var(--ink2)">';
      if(p.isPaused && p.paused){
        var tnames=p.paused.tasks.map(function(t){ return t.subject; }).join("、");
        noteCell+='<div style="color:var(--a)">⏸ 暫停 '+p.paused.cnt+' 項：'+esc(tnames)+'</div>';
      }
      noteCell+='<span>'+esc(note)+'</span>';
      if(remediation) noteCell+='<div style="margin-top:4px;padding:5px 10px;border-radius:8px;background:var(--abg);color:var(--a);font-size:12px">補救：'+esc(remediation)+'</div>';
      noteCell+='<div style="margin-top:4px"><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:11.5px;color:var(--acc);text-decoration:none">佐證 · 專案活動 ↗</a></div></td>';
      H.push(noteCell);
      H.push('</tr>');
    });
  } else {
    H.push('<tr><td colspan="5" style="padding:28px;text-align:center;color:var(--mut);font-size:13px">本期無符合條件的專案</td></tr>');
  }
  H.push('</tbody></table>');
  if(projHasMore){
    H.push('<button class="noprint" data-act="toggle" data-val="projShowAll" style="display:block;width:100%;border:none;border-top:1px solid var(--bd);background:var(--pan2);color:var(--acc);padding:11px;cursor:pointer;font:500 13px \'Noto Sans TC\',sans-serif">'+(state.projShowAll?"收合 ▴":"顯示全部 "+visibleAll.length+" 個專案 ▾")+'</button>');
  }
  H.push('</div></section>');

  // ===== 時程異動 =====
  H.push('<section id="sec-sched" style="scroll-margin-top:122px;margin-top:44px">');
  H.push('<h2 style="margin:0 0 4px;font:700 21px \'Noto Serif TC\',serif">時程異動紀錄 <span style="font:600 14px \'Noto Serif TC\',serif;color:var(--mut)">· 本期 '+v.schedRows.length+' 筆</span></h2>');
  H.push('<div style="font-size:12.5px;color:var(--mut);margin-bottom:16px">每一筆異動皆載明異動人與依據，點擊可回 OpenProject 原始留言。</div>');
  if(v.schedRows.length){
    H.push('<div style="display:grid;gap:0;border-left:2px solid var(--bd);margin-left:6px">');
    v.schedRows.forEach(function(row){
      var p=row.p, ev=row.ev;
      var d1=new Date(ev.old), d2=new Date(ev.new);
      var days=ev.old?Math.round((d2-d1)/86400000):0;
      var delta=days?(days>0?"+"+days+" 天":days+" 天"):"";
      var deltaColor=days>0?"var(--r)":"var(--g)";
      H.push('<div style="position:relative;padding:0 0 22px 26px"><span style="position:absolute;left:-6px;top:4px;width:10px;height:10px;border-radius:50%;background:var(--a);box-shadow:0 0 0 4px var(--abg)"></span>');
      H.push('<div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap"><span style="font:700 12.5px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;color:var(--mut)">'+esc(ev.at)+'</span><a href="'+esc(p.wpUrl)+'" target="_blank" style="font:500 14px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span style="font-size:12px;color:var(--mut)">'+esc(p.center+" / "+p.division+" / "+p.dept)+'</span></div>');
      H.push('<div style="margin-top:6px;display:inline-flex;align-items:center;gap:8px;background:var(--pan);border:1px solid var(--bd);border-radius:9px;padding:6px 13px;font-variant-numeric:tabular-nums;font-size:13px"><span style="color:var(--mut);text-decoration:line-through">'+esc(ev.old||"（首次設定）")+'</span><span style="color:var(--a)">→</span><span style="font-weight:700">'+esc(ev.new)+'</span><span style="color:'+deltaColor+';font-size:12px">'+esc(delta)+'</span></div>');
      H.push('<div style="margin-top:6px;font-size:12.5px;color:var(--ink2)">'+esc(ev.user)+' 異動 ｜ 依據：<a href="'+esc(p.actUrl)+'" target="_blank" style="color:var(--acc);text-decoration:none">'+esc(ev.comment||"—")+' ↗</a></div>');
      H.push('</div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:13px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無時程異動</div>');
  }
  H.push('</section>');

  // ===== 新增專案 =====
  H.push('<section id="sec-new" style="scroll-margin-top:122px;margin-top:44px">');
  H.push('<h2 style="margin:0 0 14px;font:700 21px \'Noto Serif TC\',serif">新增專案 <span style="font:600 14px \'Noto Serif TC\',serif;color:var(--mut)">· 本期 '+v.newProjs.length+' 筆 · 含審批流程</span></h2>');
  if(v.newProjs.length){
    H.push('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px">');
    v.newProjs.forEach(function(p){
      var ap=p.approval, ok=ap.status==="已審批";
      var apLine=ok?(esc(ap.user)+" 於 "+esc(ap.at)+" 核准"+(ap.note?"："+esc(ap.note):"")):("尚待審批（journal 未偵測到核准關鍵字）"+(p.latestNote?"｜"+esc(p.latestNote):""));
      H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:13px;padding:16px 18px;box-shadow:var(--shadow-s)"><div style="display:flex;align-items:center;gap:10px;margin-bottom:8px"><a href="'+esc(p.projUrl)+'" target="_blank" style="font:700 14.5px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span style="margin-left:auto;padding:3px 10px;border-radius:20px;font:700 11.5px \'Noto Sans TC\',sans-serif;background:'+(ok?"var(--gbg)":"var(--abg)")+';color:'+(ok?"var(--g)":"var(--a)")+'">'+esc(ap.status)+'</span></div><div style="font-size:12px;color:var(--mut);margin-bottom:8px;font-variant-numeric:tabular-nums">'+esc(p.center+" / "+p.division+" / "+p.dept)+' ｜ 建立 '+esc(p.created||"—")+'</div><div style="font-size:12.5px;color:var(--ink2);line-height:1.6">'+apLine+'</div><div style="margin-top:6px"><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:11.5px;color:var(--acc);text-decoration:none">佐證 · 專案活動 ↗</a></div></div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:13px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無新增專案</div>');
  }
  H.push('</section>');

  // ===== 效益 =====
  H.push('<section id="sec-benefit" style="scroll-margin-top:122px;margin-top:44px">');
  H.push('<div style="display:flex;align-items:center;gap:14px;margin-bottom:14px;flex-wrap:wrap">');
  H.push('<h2 style="margin:0;font:700 21px \'Noto Serif TC\',serif">效益達標狀態</h2>');
  var benFilterDefs=[["all","全部",v.benRows.length],["ok","達標",v.benHit.length],["bad","未達標",v.benMiss.length]];
  H.push('<div class="noprint" style="display:flex;gap:6px">');
  benFilterDefs.forEach(function(f){
    var st=f[0], on=state.benSt===st;
    var col=st==="ok"?"var(--g)":st==="bad"?"var(--r)":"var(--ink)";
    var bg=on?(st==="ok"?"var(--gbg)":st==="bad"?"var(--rbg)":"var(--accbg)"):"var(--pan)";
    var fg=on?col:"var(--ink2)", bd=on?col:"var(--bd)";
    H.push('<button data-act="benst" data-val="'+st+'" style="border:1px solid '+bd+';background:'+bg+';color:'+fg+';border-radius:20px;padding:6px 15px;cursor:pointer;font:500 12.5px \'Noto Sans TC\',sans-serif;transition:all .15s">'+f[1]+' '+f[2]+'</button>');
  });
  H.push('</div>');
  if(orgF){
    var lvlName2={center:"中心",division:"處",dept:"部"}[orgF.key];
    H.push('<button data-act="clearorg" title="清除單位篩選" style="display:inline-flex;align-items:center;gap:7px;border:1px solid var(--acc);background:var(--accbg);color:var(--acc);border-radius:20px;padding:6px 14px;cursor:pointer;font:700 12.5px \'Noto Sans TC\',sans-serif">📌 '+esc(lvlName2+"："+orgF.name)+' <span style="font-size:13px">✕</span></button>');
  }
  H.push('<div style="margin-left:auto;font-size:12px;color:var(--mut)">本期 '+v.benScope.length+' 案設有效益</div>');
  H.push('</div>');

  H.push('<div style="background:var(--pan);border:1px solid var(--bd);border-radius:16px;overflow:hidden;box-shadow:var(--shadow-s)">');
  H.push('<table style="width:100%;border-collapse:collapse"><thead><tr>');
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
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);text-align:right;font:500 13.5px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums">$ '+fmtNum(p.benefit)+'</td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd);text-align:right;font:700 13.5px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;color:'+realColor+'">$ '+fmtNum(p.realized)+'</td>');
      H.push('<td style="padding:var(--cellpad) 16px;border-bottom:1px solid var(--bd)"><div style="display:flex;align-items:center;gap:10px"><div style="flex:1;height:6px;border-radius:3px;background:var(--track);overflow:hidden"><div style="height:100%;border-radius:3px;background:'+barColor+';width:'+Math.min(100,rate)+'%"></div></div><span style="font:700 13px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;min-width:38px;text-align:right">'+rate+'%</span></div></td>');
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
  H.push('<h3 style="margin:26px 0 4px;font:700 16px \'Noto Serif TC\',serif">效益異動紀錄 <span style="font:600 13px \'Noto Serif TC\',serif;color:var(--mut)">· 本期 '+v.benNoteRows.length+' 筆</span></h3>');
  H.push('<div style="font-size:12px;color:var(--mut);margin-bottom:12px">效益為專案層欄位，數值異動由 PM 於 OpenProject 留言登記；以下為含「效益」關鍵字之佐證。</div>');
  if(v.benNoteRows.length){
    H.push('<div style="display:grid;gap:8px">');
    v.benNoteRows.forEach(function(row){
      var p=row.p, n=row.n;
      H.push('<div style="display:flex;align-items:baseline;gap:14px;background:var(--pan);border:1px solid var(--bd);border-radius:11px;padding:11px 16px;flex-wrap:wrap"><span style="font:700 12.5px \'Noto Serif TC\',serif;font-variant-numeric:tabular-nums;color:var(--mut)">'+esc(n.at)+'</span><a href="'+esc(p.projUrl)+'" target="_blank" style="font:500 13.5px \'Noto Sans TC\',sans-serif;color:var(--ink);text-decoration:none">'+esc(p.name)+'</a><span style="font-size:12px;color:var(--mut)">'+esc(n.user)+' 登記</span><a href="'+esc(p.actUrl)+'" target="_blank" style="font-size:12.5px;color:var(--ink2);text-decoration:none;flex:1;min-width:220px">'+esc(n.text||"—")+' ↗</a></div>');
    });
    H.push('</div>');
  } else {
    H.push('<div style="background:var(--pan);border:1px dashed var(--bd2);border-radius:13px;padding:22px;text-align:center;color:var(--mut);font-size:13px">本期無效益相關異動留言</div>');
  }
  H.push('</section>');

  // Footer
  H.push('<footer style="margin-top:56px;padding-top:20px;border-top:1px solid var(--bd);font-size:11.5px;color:var(--mut);line-height:1.9;text-align:center">本報表所有專案 / 任務 / 異動事件均可點擊連回 OpenProject 佐證。口徑：部門＝專案自訂欄位；處別＝設定檔 dept_to_division 對照；中心＝設定檔 division_to_center 對照。<br>基準完成日取自任務時程異動紀錄之最初值；補救措施 / 審批狀態目前以 journal 關鍵字偵測（正式版接自訂欄位）。</footer>');

  H.push('</main>');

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
    if(!a) return;
    var on=id===cur;
    a.style.background=on?"var(--ink)":"transparent";
    a.style.color=on?"var(--bg)":"var(--ink2)";
    var c=document.getElementById("navcnt-"+id);
    if(c) c.style.color=on?"var(--bg)":"var(--mut)";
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
    srv = HTTPServer(("0.0.0.0", SERVER_PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已停止。")
        srv.server_close()


if __name__ == "__main__":
    main()
