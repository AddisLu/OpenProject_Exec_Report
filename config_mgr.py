# -*- coding: utf-8 -*-
"""
config_mgr.py — OpenProject 連線設定管理
相容 Python 3.8.10+
"""

import os
import json
from typing import Dict, Any

VERSION = "4.0.0"  # 2026-07-01 處級主管儀表板：多部門聯集 + 三大高階指標

# 預設設定檔路徑
_DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")

# 預設值（可被 config.json 或環境變數覆蓋）
_DEFAULTS = {
    "op_base_url": "https://your-openproject.example.com",
    "op_api_key": "",
    "group_id": "",           # 保留向下相容（部級單一群組）
    "group_ids": "",          # 處級：逗號分隔的多個部門 Group ID，例如 "7,8,9"
    "view_mode": "group",      # "group" | "project"
    "project_ids": "",         # 逗號分隔的專案 ID，例如 "3,5,12"
    "page_size": 100,
    # ── 處級效益指標設定 ──────────────────────────────
    "benefit_field_id": "",    # 專案效益數值自訂欄位 key，例如 "customField1"
    "benefit_targets": {},     # 每月效益目標 {年(str): {月(str "1".."12"): 數值}}
    "benefit_dept_codes": "",  # 效益統計要納入的部門代碼（逗號分隔），空=不依部門過濾
    "dept_field_id": "customField8",  # 部門代碼自訂欄位 key
    "manpower_field_id": "",   # 人力節省數值自訂欄位 key（整數），例如 "customField2"
    "eproject_field_id": "",   # e-project 布林自訂欄位 key，例如 "customField9"
    "category_field_id": "",   # 專案類別（清單/enum）自訂欄位 key，例如 "customField10"
    # 排除的專案狀態（code 或 譯名，逗號分隔）——這些狀態的專案不納入任何計算
    "excluded_project_statuses": "discontinued,已中止,已終止",
    "project_done_threshold": 90,  # 專案視為「完成」的任務結案率門檻（百分比 0-100）
    # ── 治理報表：三層階層 + 稽核關鍵字 ──────────────
    "dept_to_division": {},    # 部→處 對照 {部門名: 處名}
    "division_to_center": {},  # 處→中心 對照 {處名: 中心名}
    "anchor_rule": "latest_due",  # Due Date 任務辨識規則
    "remediation_keywords": "補救,對策,改善,補正,對應措施,矯正,remediation,action",
    "approval_keywords": "審批,核准,核定,批准,同意,approve,approved,簽核",
}


def get_group_id() -> str:
    return str(get_config("group_id", ""))


def get_group_ids() -> list:
    """回傳多個部門 Group ID 清單 (字串)，例如 ['7','8','9']。

    處級主管以此界定要監控的多個「部」；空清單時交由呼叫端決定行為
    （DEMO 模式會回傳全部假成員）。若未設定 group_ids 但有舊的 group_id，
    自動退回單一群組以維持向下相容。
    """
    raw = str(get_config("group_ids", "")).strip()
    if raw:
        return [g.strip() for g in raw.split(",") if g.strip()]
    # 向下相容：沿用舊的單一 group_id
    legacy = str(get_config("group_id", "")).strip()
    return [legacy] if legacy else []


def get_benefit_field_id() -> str:
    """回傳專案效益數值自訂欄位 key（例如 'customField1'）。"""
    return str(get_config("benefit_field_id", "")).strip()


def get_benefit_dept_codes() -> list:
    """回傳效益統計要納入的部門代碼清單（customField8 值），例如 ['DAMAC0']。

    對應「處級=某部門」的語意：只把該部門所屬專案的效益計入。
    空清單代表不依部門過濾，沿用 team_wps（監控成員有參與的專案）口徑。
    """
    raw = str(get_config("benefit_dept_codes", "")).strip()
    if not raw:
        return []
    return [c.strip() for c in raw.split(",") if c.strip()]


def get_dept_field_id() -> str:
    """回傳部門代碼自訂欄位 key（預設 'customField8'）。"""
    return str(get_config("dept_field_id", "customField8")).strip() or "customField8"


def get_manpower_field_id() -> str:
    """回傳人力節省數值自訂欄位 key（例如 'customField2'）。"""
    return str(get_config("manpower_field_id", "")).strip()


def get_eproject_field_id() -> str:
    """回傳 e-project 布林自訂欄位 key（例如 'customField9'）。"""
    return str(get_config("eproject_field_id", "")).strip()


def get_category_field_id() -> str:
    """回傳專案類別（清單/enum）自訂欄位 key（例如 'customField10'）。"""
    return str(get_config("category_field_id", "")).strip()


def get_excluded_project_statuses() -> list:
    """回傳要排除的專案狀態清單（code 或譯名），例如 ['discontinued','已中止']。

    這些狀態的專案（如『已中止/已終止』）不納入任何報表計算，避免資料庫大量
    已終止專案污染數據。可於 config.json / 環境變數 OP_EXCLUDED_PROJECT_STATUSES 覆蓋。
    """
    raw = get_config("excluded_project_statuses", "discontinued,已中止,已終止")
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [s.strip() for s in str(raw or "").split(",") if s.strip()]


def get_dept_to_division() -> Dict[str, str]:
    """回傳 部→處 對照表 {部門名: 處名}；未設定回傳空 dict。"""
    raw = get_config("dept_to_division", {})
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def get_division_to_center() -> Dict[str, str]:
    """回傳 處→中心 對照表 {處名: 中心名}；未設定回傳空 dict。"""
    raw = get_config("division_to_center", {})
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _split_keywords(raw) -> list:
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [k.strip() for k in str(raw or "").split(",") if k.strip()]


def get_remediation_keywords() -> list:
    """回傳判定『補救措施』留言的關鍵字清單。"""
    return _split_keywords(get_config("remediation_keywords", ""))


def get_approval_keywords() -> list:
    """回傳判定『審批 / 核准』留言的關鍵字清單。"""
    return _split_keywords(get_config("approval_keywords", ""))


def get_project_done_threshold() -> float:
    """回傳專案視為『完成』的任務結案率門檻（0.0~1.0）。

    設定值為百分比（0-100）；例如 90 代表『任務結案率 ≥ 90% 即視為完成』。
    100 代表沿用最嚴謹的『整案全部結案才算完成』。超出範圍會夾到 0~100。
    """
    try:
        pct = float(get_config("project_done_threshold", 90))
    except (ValueError, TypeError):
        pct = 90.0
    pct = max(0.0, min(100.0, pct))
    return pct / 100.0


def get_benefit_targets() -> Dict[str, Dict[str, float]]:
    """回傳每月效益目標 {年: {月: 數值}}，數值一律轉為 float，無法解析者略過。"""
    raw = get_config("benefit_targets", {})
    if not isinstance(raw, dict):
        return {}
    out = {}  # type: Dict[str, Dict[str, float]]
    for year, months in raw.items():
        if not isinstance(months, dict):
            continue
        row = {}  # type: Dict[str, float]
        for month, val in months.items():
            try:
                row[str(month)] = float(val)
            except (ValueError, TypeError):
                pass
        if row:
            out[str(year)] = row
    return out


def get_view_mode() -> str:
    """回傳 'group' 或 'project'。"""
    mode = str(get_config("view_mode", "group")).strip().lower()
    return mode if mode in ("group", "project") else "group"


def get_project_ids() -> list:
    """回傳專案 ID 清單 (字串)，例如 ['3','5','12']。"""
    raw = str(get_config("project_ids", "")).strip()
    if not raw:
        return []
    return [pid.strip() for pid in raw.split(",") if pid.strip()]


def _load_json_config(path: str) -> Dict[str, Any]:
    """從 JSON 檔讀取設定，若檔案不存在回傳空字典。"""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def get_config(key: str, default: Any = None) -> Any:
    """
    取得設定值，優先順序：
      1. 環境變數 (全大寫，前綴 OP_)
      2. config.json
      3. _DEFAULTS
      4. 呼叫端給的 default
    """
    # 1) 環境變數
    env_key = "OP_{}".format(key.upper())
    env_val = os.environ.get(env_key)
    if env_val is not None:
        return env_val

    # 2) JSON 設定檔
    json_cfg = _load_json_config(_DEFAULT_CONFIG_PATH)
    if key in json_cfg:
        return json_cfg[key]

    # 3) 內建預設
    if key in _DEFAULTS:
        return _DEFAULTS[key]

    return default


def get_base_url() -> str:
    return str(get_config("op_base_url", ""))


def get_api_key() -> str:
    return str(get_config("op_api_key", ""))


def load_all_config() -> Dict[str, Any]:
    """讀取 config.json 的完整內容（供設定頁面顯示）。"""
    cfg = _load_json_config(_DEFAULT_CONFIG_PATH)
    # 確保關鍵欄位存在
    for k, v in _DEFAULTS.items():
        if k not in cfg:
            cfg[k] = v
    return cfg


def save_config(data: Dict[str, Any]) -> None:
    """
    將設定寫入 config.json。
    只更新傳入的 key，保留原有的其他 key。
    """
    existing = _load_json_config(_DEFAULT_CONFIG_PATH)
    existing.update(data)
    with open(_DEFAULT_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=4)
        f.write("\n")
