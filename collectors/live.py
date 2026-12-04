"""
collectors/live.py

All live metrics — refreshed every 30 minutes.
Pulls from: Supabase coo.v_live (maintenance metrics from the ETL's public.melds,
past_due_tasks from Atlas work.tasks) and Missive.

  Maintenance Stalls (all exclude project melds; clocks start at next business hour):
    - wo_not_triaged_24h    : Active melds still PENDING_ASSIGNMENT > 24 biz-hours
    - stalled_wo_72h        : Active melds with no update in 72h (business-hour adjusted)
    - time_to_triage_hours  : Rolling 30d avg business-hours from creation → assignment

  Execution:
    - past_due_tasks        : Tasks where Task Due = "Past Due" (Atlas work.tasks, computed in
                              Supabase coo.v_live; Ops Hub Airtable stops updating Dec 5)

  Communication:
    - inboxes_over_50       : Individual staff members with > 50 open conversations (incl. team inbox assigned/unassigned)
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta, date

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

from airtable_writer import MetricSnapshot, _today
import alerts
import supabase_writer


AFP_BASE_ID = os.environ.get("AFP_BASE_ID", "appg8MZ0eQP6CFyfZ")
BPM_BASE_ID = os.environ.get("BPM_BASE_ID", "apprp203tCiyHl6Dw")
MISSIVE_TOKEN = os.environ.get("MISSIVE_TOKEN", "")
MISSIVE_BASE = "https://public.missiveapp.com/v1"
INBOX_THRESHOLD = int(os.environ.get("MISSIVE_INBOX_THRESHOLD", "50"))

ET = ZoneInfo("America/New_York")
BIZ_START = 9   # 9am ET
BIZ_END   = 17  # 5pm ET

UNTRIAGED_STATUS = "PENDING_ASSIGNMENT"
CLOSED_STATUSES  = {"COMPLETED", "MANAGER_CANCELED", "TENANT_CANCELED", "CANCELLED", "CANCELED"}
DETAIL_CAP = 50

# Estimate statuses that justify a meld being untriaged — exclude from wo_not_triaged_24h
ESTIMATE_PENDING_STATUSES = {
    "ESTIMATE_PENDING_ACCEPTANCE",
    "ESTIMATE_PENDING_APPROVAL",
    "ESTIMATE_IN_PROGRESS",
    "ESTIMATE_SUBMITTED",
}

# Service/bot accounts and former staff to exclude from individual inbox counts
SKIP_USER_NAMES = {"BPM-DOS Team", "Marchenka White", "Jeff Stoddard", "Emily Clay"}


def collect(api_key: str) -> list[MetricSnapshot]:
    snapshots = []
    snapshots += _maintenance(api_key)
    snapshots += _execution(api_key)
    snapshots += _missive()
    return snapshots


# ---------------------------------------------------------------------------
# Business hours helper
# ---------------------------------------------------------------------------

def effective_biz_start(dt: datetime) -> datetime:
    """
    If dt falls during business hours (Mon-Fri 9am-5pm ET), return dt unchanged.
    If dt is before 9am on a weekday, return 9am that day.
    If dt is after 5pm or on a weekend, return 9am ET of the next business day.
    """
    if dt is None:
        return None
    dt_et = dt.astimezone(ET)
    weekday = dt_et.weekday()  # 0=Mon … 6=Sun
    hour    = dt_et.hour

    if weekday < 5 and BIZ_START <= hour < BIZ_END:
        return dt_et  # already in business hours

    d = dt_et.date()

    if weekday < 5 and hour < BIZ_START:
        # Before 9am on a weekday — same day open
        return datetime(d.year, d.month, d.day, BIZ_START, 0, 0, tzinfo=ET)

    # After hours or weekend
    if weekday == 4:    # Friday after hours → Monday
        days_forward = 3
    elif weekday == 5:  # Saturday → Monday
        days_forward = 2
    elif weekday == 6:  # Sunday → Monday
        days_forward = 1
    else:               # Mon–Thu after hours → next day
        days_forward = 1

    next_biz = d + timedelta(days=days_forward)
    return datetime(next_biz.year, next_biz.month, next_biz.day, BIZ_START, 0, 0, tzinfo=ET)


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

_MAINTENANCE_METRICS = (
    ("wo_not_triaged_24h",   "Maintenance Stalls"),
    ("stalled_wo_72h",       "Maintenance Stalls"),
    ("capex_0_30d",          "CapEx Aging"),   # 0-42 days since assignment
    ("capex_30_45d",         "CapEx Aging"),   # 42-56 days
    ("capex_45d_plus",       "CapEx Aging"),   # 56+ days
    ("time_to_triage_hours", "Maintenance Stalls"),
)


def _maintenance(api_key: str) -> list[MetricSnapshot]:
    """Maintenance metrics computed in Supabase coo.v_live from the ETL's public.melds
    and meld_estimates, with the same rules as before (business-hour clocks, turn and
    CapEx exclusions, CapEx age groups 0-42 / 42-56 / 56+ days)."""
    rows = supabase_writer.rpc("coo_live_metrics", label="live/maintenance")
    if rows is None:
        return []
    by_key = {r.get("key"): r for r in rows}
    out: list[MetricSnapshot] = []
    for metric, category in _MAINTENANCE_METRICS:
        r = by_key.get(metric)
        if r is None:   # time_to_triage_hours has no row when nothing qualifies
            continue
        out.append(MetricSnapshot(
            metric=metric,
            category=category,
            source="Supabase",
            value=float(r.get("value") or 0),
            secondary_value=None if r.get("secondary_value") is None else float(r["secondary_value"]),
            detail=r.get("detail"),
            status=r.get("status"),
        ))
    return out


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _execution(api_key: str) -> list[MetricSnapshot]:
    """past_due_tasks, computed in Supabase coo.v_live from Atlas work.tasks:
    Task Due = 'Past Due' and Status not Complete / N/A / Project Cancelled."""
    rows = supabase_writer.rpc("coo_live_metrics", label="live/past_due_tasks")
    row = next((r for r in rows or [] if r.get("key") == "past_due_tasks"), None)
    if row is None:
        return []
    value = float(row.get("value") or 0)
    return [MetricSnapshot(
        metric="past_due_tasks",
        category="Execution",
        source="Supabase",
        value=value,
        status=row.get("status") or _threshold(value, warn=5, critical=15),
    )]


# ---------------------------------------------------------------------------
# Missive — shared team inbox conversation counts
# ---------------------------------------------------------------------------

def _missive() -> list[MetricSnapshot]:
    if not MISSIVE_TOKEN:
        print("  [live/missive] MISSIVE_TOKEN not set — skipping")
        return []

    headers = {
        "Authorization": f"Bearer {MISSIVE_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        org_id = _get_org_id(headers)
        teams = _discover_teams_live(headers, org_id)
        print(f"  [live/missive] discovered {len(teams)} team inboxes: {list(teams.values())}")

        inbox_counts = {}
        for team_id, team_name in teams.items():
            assigned, unassigned = _count_team_inbox(headers, team_id)
            inbox_counts[team_name] = {
                "assigned": assigned,
                "unassigned": unassigned,
                "total": assigned + unassigned,
            }
            print(f"  [live/missive] {team_name}: {assigned + unassigned} total "
                  f"({assigned} assigned, {unassigned} unassigned)")

    except Exception as e:
        print(f"  [live/missive] failed: {e}")
        alerts.error("live/missive", "Missive inbox counts failed - inboxes_over_50 shows the fallback value", exc=e)
        return [MetricSnapshot(
            metric="inboxes_over_50",
            category="Communication Backlog",
            source="Missive",
            value=0.0,
            value_text="None",
            status="OK",
        )]

    # Inboxes over threshold trigger the alert
    over = {name: data for name, data in inbox_counts.items()
            if data["total"] > INBOX_THRESHOLD}
    count_over = len(over)

    # Detail includes ALL inboxes sorted by total (for full picture in modal)
    detail_lines = [
        f"{name}|{data['total']}|{data['assigned']}|{data['unassigned']}"
        for name, data in sorted(inbox_counts.items(), key=lambda x: -x[1]["total"])
    ]

    return [MetricSnapshot(
        metric="inboxes_over_50",
        category="Communication Backlog",
        source="Missive",
        value=float(count_over),
        value_text=", ".join(
            name for name in sorted(over, key=lambda n: -over[n]["total"])
        ) if over else "None",
        detail="\n".join(detail_lines) if detail_lines else None,
        status="Critical" if count_over > 0 else "OK",
    )]


def _discover_teams_live(headers: dict, org_id: str, pages: int = 4) -> dict:
    """
    Discover shared team inbox IDs from recent conversations.
    Returns {team_id: team_name}.
    """
    teams = {}
    params = {"organization": org_id, "all": "true", "limit": 50}
    for _ in range(pages):
        resp = requests.get(f"{MISSIVE_BASE}/conversations", headers=headers,
                            params=params, timeout=30)
        if resp.status_code != 200:
            break
        convos = resp.json().get("conversations", [])
        if not convos:
            break
        for c in convos:
            t = c.get("team")
            if not t:
                continue
            tid  = t.get("id")
            name = t.get("name") or ""
            if tid and name and name not in SKIP_USER_NAMES:
                teams[tid] = name
        if len(convos) < 50:
            break
        oldest_ts = min(c.get("last_activity_at", 0) for c in convos if isinstance(c, dict))
        params = {"organization": org_id, "all": "true", "limit": 50, "until": oldest_ts}
    return teams


def _count_team_inbox(headers: dict, team_id: str,
                      max_pages: int = 20, cutoff_days: int = 90) -> tuple[int, int]:
    """
    Count conversations in the team inbox, split by assigned vs unassigned.

    - Unassigned: team_inbox={id} — mirrors Missive's gray badge exactly.
    - Assigned: team_all={id} filtered to any user with assigned=True.
      Assigned conversations reliably clear their flag on close/archive,
      so team_all is accurate for this subset.

    Returns (assigned_count, unassigned_count).
    """
    cutoff_ts = int(time.time()) - cutoff_days * 86400

    # --- unassigned: team_inbox is the source of truth ---
    unassigned = 0
    seen_ids: set[str] = set()
    params: dict = {"team_inbox": team_id, "limit": 50}
    for _ in range(max_pages):
        resp = requests.get(f"{MISSIVE_BASE}/conversations", headers=headers,
                            params=params, timeout=30)
        if resp.status_code != 200:
            break
        convos = resp.json().get("conversations", [])
        if not convos:
            break
        for convo in convos:
            cid = convo.get("id")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                unassigned += 1
        if len(convos) < 50:
            break
        oldest_ts = min(c.get("last_activity_at", 0) for c in convos if isinstance(c, dict))
        params = {"team_inbox": team_id, "limit": 50, "until": oldest_ts}

    # --- assigned: team_all filtered to assigned=True ---
    assigned = 0
    assigned_seen: set[str] = set()
    params = {"team_all": team_id, "limit": 50}
    for _ in range(max_pages):
        resp = requests.get(f"{MISSIVE_BASE}/conversations", headers=headers,
                            params=params, timeout=30)
        if resp.status_code != 200:
            break
        convos = resp.json().get("conversations", [])
        if not convos:
            break
        for convo in convos:
            cid = convo.get("id")
            if cid and cid not in assigned_seen:
                users = convo.get("users") or []
                if any(u.get("assigned") for u in users):
                    assigned_seen.add(cid)
                    assigned += 1
        if len(convos) < 50:
            break
        oldest_ts = min(c.get("last_activity_at", 0) for c in convos if isinstance(c, dict))
        if oldest_ts and oldest_ts < cutoff_ts:
            break
        params = {"team_all": team_id, "limit": 50, "until": oldest_ts}

    return assigned, unassigned


# ---------------------------------------------------------------------------
# Missive API helpers
# ---------------------------------------------------------------------------

def _get_org_id(headers):
    resp = requests.get(f"{MISSIVE_BASE}/organizations", headers=headers, timeout=15)
    resp.raise_for_status()
    return resp.json()["organizations"][0]["id"]


def _submit_report(headers, org_id, start_ts, end_ts, filter_key, filter_id) -> str:
    payload = {"reports": {"organization": org_id, "start": start_ts, "end": end_ts,
                           "time_zone": "America/New_York", filter_key: [filter_id]}}
    resp = requests.post(f"{MISSIVE_BASE}/analytics/reports", headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()["reports"]["id"]


def _poll_report(headers, report_id, timeout=60) -> dict:
    url = f"{MISSIVE_BASE}/analytics/reports/{report_id}"
    deadline = time.time() + timeout
    time.sleep(5)
    while time.time() < deadline:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code == 200:
            return r.json()
        if r.status_code not in (202, 404):
            r.raise_for_status()
        time.sleep(5)
    raise TimeoutError(f"Report {report_id} timed out")


def _fetch_reports_parallel(headers, org_id, start_ts, end_ts, items: list,
                             filter_key: str = "teams") -> dict:
    """Submit all reports staggered, poll in parallel. Returns {name: report}."""
    submitted = {}
    for entity_id, entity_name in items:
        try:
            rid = _submit_report(headers, org_id, start_ts, end_ts, filter_key, entity_id)
            submitted[entity_name] = rid
        except Exception as e:
            print(f"  [missive] Submit failed for {entity_name}: {e}")
            alerts.error("live/missive", f"analytics report submit failed for {entity_name}", exc=e)
        time.sleep(1.5)

    results = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(_poll_report, headers, rid): name
                   for name, rid in submitted.items()}
        for future in as_completed(futures):
            name = futures[future]
            try:
                results[name] = future.result()
            except Exception as e:
                print(f"  [missive] Poll failed for {name}: {e}")
                alerts.error("live/missive", f"analytics report poll failed for {name}", exc=e)

    return results


def _mv(d, key):
    m = d.get(key, {})
    return m.get("v") if isinstance(m, dict) else None


def _parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return None


def _threshold(value, warn, critical):
    if value >= critical:
        return "Critical"
    if value >= warn:
        return "Warning"
    return "OK"
