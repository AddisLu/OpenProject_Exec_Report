# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-page **executive governance report** for senior managers (處級/部級主管), rendered from live OpenProject data. It answers five boss-level questions per project: on-time completion status, schedule-change audit trail, new-project approval records, benefit (效益) realization vs. target, and benefit-change audit trail. Every project / task / change event in the report links back to its source page in OpenProject as evidence (佐證).

Hard constraints (do not break these):
- **Pure Python 3.8.10+, standard library only, zero third-party packages.** No pip installs, no Flask/requests/pandas — HTTP client is `urllib`, server is `http.server`, JSON is stdlib. Code targets 3.8 syntax even though 3.12 may be installed locally (note the `# type:` comment annotations rather than inline annotations in `op_api.py`).
- The report is meant to be launched by double-clicking `run_dashboard.py`.

Comments, docstrings, and UI strings are in Traditional Chinese — match that when editing.

## Running

```bash
python run_dashboard.py      # starts server on :8504, opens browser
```

There is no build, no lint config, and **no test suite**. Verify changes by running the server and loading `http://localhost:8504`.

Routes (served by `Handler` in `dashboard.py`): `/` (report, or a loading page while the model builds in the background), `/settings` (GET form / POST save), `/refresh` (clears cache → rebuild).

### Demo mode (how to develop offline)

The production OpenProject is on a LAN (`http://192.168.72.2/...`) that is usually unreachable. `op_api._is_demo_mode()` returns true when `op_base_url`/`op_api_key` are unset **or the URL contains `example.com`**, which swaps every real API call for generated fixtures. Force it via env vars (env overrides `config.json`):

```bash
OP_OP_BASE_URL=https://demo.example.com/x OP_OP_API_KEY=x OP_GROUP_IDS=7,8,9 python run_dashboard.py
```

Demo group IDs are **7, 8, 9** (see `_DEMO_GROUP_MEMBERS`), not the `group_ids` in `config.json`.

## Architecture

Three modules, one direction of dependency: `dashboard.py → op_api.py → config_mgr.py`.

### `config_mgr.py` — configuration
Resolves settings with precedence **env var (`OP_` + UPPERCASE key) → `config.json` → `_DEFAULTS` → caller default** (`get_config`). Typed accessors (`get_group_ids`, `get_benefit_targets`, `get_dept_to_division`, …) wrap `get_config` and coerce types. `save_config` merges into `config.json`. The settings page reads/writes through here. Note the double-prefix env quirk: config key `op_base_url` → env var `OP_OP_BASE_URL`.

### `op_api.py` — OpenProject REST wrapper
Wraps the HAL+JSON `/api/v3` API (HTTP Basic auth: user `apikey`, password = API key). Every public getter (`get_work_packages`, `get_projects`, `get_group_members`, `get_project_benefit`, …) dispatches to a `_real_*` or `_demo_*` implementation based on `_is_demo_mode()` — **when adding an API call, implement BOTH halves**.

Key behaviors:
- `_normalize_wp` / `_normalize_project` / `_normalize_user` flatten nested HAL `_links`/duration fields into flat dicts (`wp["assignee_id"]`, `wp["is_closed"]`, `wp["due_date"]`, etc.). Everything upstream consumes the flat shape, never raw HAL.
- "Closed" and "milestone" are decided dynamically by fetching `/statuses` and `/types` maps (cached), not by hardcoded names — see `_load_status_map` / `_is_status_closed`.
- Work-time fields distinguish self-value (`estimatedTime`) from subtree-rollup (`derived*`); do **not** fall back self→derived or parent/child totals double-count (see the v3.4.1 note in `_normalize_wp`).
- Paged list fetches (`_api_get_all_pages`) and activity fetches parallelize with `ThreadPoolExecutor`, falling back to serial on failure. `_sanitize_surrogates` guards against bad UTF-8 from the API.

### `dashboard.py` — model building + rendering + HTTP server
Two distinct halves:

**1. `build_model(force=False)`** — the real logic. Assembles the per-project report model, cached for `_CACHE_TTL` (300s) in `_model_cache`. Pipeline: get union of members across `group_ids` → fetch all work packages → keep only team tasks (`_get_team_tasks`) → group by project → per project pick an **anchor** task (`_pick_anchor`: latest due date among *open* tasks, falling back to closed) → **parallel-fetch the anchor's activity journal** (the main latency source, capped at `MAX_ACTIVITY_FETCH=120`) → derive schedule-change events, approval status, benefit notes, remediation notes from the journal via keyword scanning. OpenProject has no native approval/remediation fields, so these are inferred from journal comments using the keyword lists in `config.json`.

**2. Rendering (`render_page` → `_model_to_payload` → `_HTML`)** — a self-contained vanilla-JS SPA. `_model_to_payload` serializes the model into the exact JSON field names the JS expects; `_HTML` is a giant raw string (CSS + JS, full of `{}`) into which data is injected by **`.replace("/*__DATA__*/null", blob)` — never `str.format`/f-strings** (braces would break). See the memory note below.

**Server**: `Handler(BaseHTTPRequestHandler)` + `_ensure_background_build` kick off model building on a thread at startup so the browser shows `_LOADING` within ~1s instead of blocking.

### The UI is a ported design prototype
`dashboard.py`'s HTML/JS layer is a hand-port of the Claude Design prototype **"Governance Report.dc.html"** (project `c988261a-...`). Its `report_data.js` is the **reference logic spec** — the JS `computeView`/`overviewAgg`/`decorate`/`periodWindow` functions inside `_HTML` mirror it verbatim, and the Python `period_window` mirrors the period math. Keep them in sync when governance logic changes. Details in `memory/governance-report-ui-port.md`.

## Governance domain model (three-tier org rollup)

`config.json` maps **部門代碼 (dept code, from work-package custom field `dept_field_id`, default `customField8`) → 部→處 (`dept_to_division`) → 處→中心 (`division_to_center`)**. Benefit values come from the project custom field `benefit_field_id`; monthly targets live in `benefit_targets` (`{year: {month: amount}}`). A project counts as "done" when its task-closure rate ≥ `project_done_threshold` (percent). Keyword lists (`remediation_keywords`, `approval_keywords`) drive the journal-scanning inference described above.
