"""
collectors/weekly.py

Weekly metrics — written every Sunday night after Rippling sync completes.
period_date = Monday of the prior week (the week just ended).

  - brm_utilization_pct : Allocated Estimated Billable Hours from Work Logs / (tech_count × 40h)
  - wo_assigned_pct     : % of whole active meld pipeline assigned (excl. project melds),
                          computed in Supabase coo.v_live from the ETL's public.melds
  - leasing_velocity    : Avg days Date Activated -> Leased outcome for cycles closed that week
                          (Atlas leasing.lease_up_cycles, computed in Supabase coo.v_weekly_leasing_velocity)
  - sla_pct             : Per-user SLA%, top 3 offenders in detail (prior Mon–Sun window)
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone, timedelta, date

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from pyairtable import Api

from airtable_writer import MetricSnapshot, _today
import alerts
import supabase_writer


AFP_BASE_ID      = os.environ.get("AFP_BASE_ID", "appg8MZ0eQP6CFyfZ")
LEASING_BASE_ID  = "appAZr2BlFWD11rSQ"   # Leasing Database
LEASE_UP_TABLE   = "tblGdXesu731CLnBF"   # Lease-Up Cycles
MISSIVE_TOKEN    = os.environ.get("MISSIVE_TOKEN", "")
MISSIVE_BASE     = "https://public.missiveapp.com/v1"
BRM_TARGET_PCT   = 85.0

# Service/bot accounts to exclude from SLA reporting
SKIP_USER_NAMES = {"BPM-DOS Team", "Reva Nowell", "Evan Mayo", "Jesse Leichtentritt"}


def collect(api_key: str) -> list[MetricSnapshot]:
    now = datetime.now(timezone.utc)
    days_since_monday = now.weekday()
    prior_monday = (now - timedelta(days=days_since_monday + 7)).date()
    prior_sunday = prior_monday + timedelta(days=6)
    prior_monday_str = prior_monday.isoformat()
    prior_sunday_str = prior_sunday.isoformat()

    snapshots = []
    snapshots += _brm_utilization(api_key, prior_monday_str, prior_monday, prior_sunday_str)
    snapshots += _wo_assigned(api_key, prior_monday)
    snapshots += _leasing_velocity(api_key, prior_monday, prior_monday + timedelta(days=6), prior_monday)
    snapshots += _sla(prior_monday, prior_monday, prior_sunday)
    return snapshots


# ---------------------------------------------------------------------------
# BRM Utilization — Work Logs only (Allocated Estimated Billable Hours)
# ---------------------------------------------------------------------------

def _brm_utilization(api_key: str, week_start_str: str, week_date: date,
                     week_end_str: str) -> list[MetricSnapshot]:
    week_end_date = date.fromisoformat(week_end_str)
    try:
        afp_key = os.environ.get("AFP_API_KEY") or api_key
        logs = Api(afp_key).base(AFP_BASE_ID).table("Work Logs").all(
            fields=["Allocated Estimated Billable Hours", "TechName"],
            formula=(
                f"AND("
                f"IS_AFTER({{CheckIn}}, '{week_start_str}'), "
                f"IS_BEFORE({{CheckIn}}, '{week_end_str}')"
                f")"
            ),
        )

        # Sum billed hours and break down by tech
        tech_hours: dict[str, float] = {}
        for rec in logs:
            f = rec["fields"]
            hrs = float(f.get("Allocated Estimated Billable Hours") or 0)
            tech = (f.get("TechName") or "Unknown").strip()
            tech_hours[tech] = tech_hours.get(tech, 0) + hrs

        total_billed = sum(tech_hours.values())
        tech_count = int(os.environ.get("BRM_TECH_COUNT", "0"))
        hours_per_tech = float(os.environ.get("BRM_HOURS_PER_TECH_WEEK", "40"))

        detail_lines = [f"{tech}: {hrs:.1f}h" for tech, hrs in sorted(tech_hours.items())]

        if tech_count > 0:
            available = tech_count * hours_per_tech
            pct = round(min(total_billed / available * 100, 100), 2)
            return [MetricSnapshot(
                metric="brm_utilization_pct",
                category="Weekly KPI",
                source="Airtable",
                value=pct,
                secondary_value=total_billed,
                target=BRM_TARGET_PCT,
                value_text=f"{pct}% ({total_billed:.1f}h billed / {available:.0f}h available)",
                detail="\n".join(detail_lines),
                status=_util_status(pct),
                period_date=week_date,
                period_end=week_end_date,
            )]
        else:
            return [MetricSnapshot(
                metric="brm_utilization_pct",
                category="Weekly KPI",
                source="Airtable",
                value=total_billed,
                target=BRM_TARGET_PCT,
                value_text=f"{total_billed:.1f}h billed (set BRM_TECH_COUNT for %)",
                detail="\n".join(detail_lines),
                status="Warning",
                period_date=week_date,
                period_end=week_end_date,
            )]
    except Exception as e:
        print(f"  [weekly] brm_utilization failed: {e}")
        alerts.error("weekly/brm_utilization", "metric not written", exc=e)
    return []


# ---------------------------------------------------------------------------
# WOs Assigned % — whole pipeline, exclude project melds
# ---------------------------------------------------------------------------

def _wo_assigned(api_key: str, week_date: date) -> list[MetricSnapshot]:
    """WO assigned % at the time of the weekly run, from Supabase coo.v_live."""
    rows = supabase_writer.rpc("coo_live_metrics", label="weekly/wo_assigned")
    row = next((r for r in rows or [] if r.get("key") == "wo_assigned_pct"), None)
    if row is None:
        return []
    pct = float(row.get("value") or 0)
    return [MetricSnapshot(
        metric="wo_assigned_pct",
        category="Weekly KPI",
        source="Supabase",
        value=pct,
        secondary_value=float(row.get("secondary_value") or 0),
        status=row.get("status") or _assignment_status(pct),
        period_date=week_date,
    )]


# ---------------------------------------------------------------------------
# Leasing Velocity — avg days from AvailableOn to CountersignedDate
# ---------------------------------------------------------------------------

def _leasing_velocity(api_key: str, week_start: date, week_end: date,
                      week_date: date) -> list[MetricSnapshot]:
    """
    Computed in Supabase (coo.v_weekly_leasing_velocity over Atlas leasing.lease_up_cycles):
    average days from Date Activated to the Leased outcome for cycles that closed in the
    week (Mon-Sun), with the lease count. Same rule as before; the Airtable Leasing base
    stops updating at the Dec 5 switch.
    """
    rows = supabase_writer.rpc("coo_weekly_metrics", {"p_week_of": week_start.isoformat()},
                               label="weekly/leasing_velocity")
    row = next((r for r in rows or [] if r.get("key") == "leasing_velocity"), None)
    if row is None:
        if rows is not None:
            alerts.error("weekly/leasing_velocity", f"no leasing_velocity row for the week of {week_start}")
        return []
    return [MetricSnapshot(
        metric="leasing_velocity",
        category="Weekly KPI",
        source="Supabase",
        value=float(row.get("value") or 0),
        secondary_value=float(row.get("secondary_value") or 0),
        value_text=row.get("value_text"),
        status=row.get("status"),
        period_date=week_date,
        period_end=week_end,
    )]


# ---------------------------------------------------------------------------
# SLA % — per-user, top 3 offenders
# ---------------------------------------------------------------------------

def _sla(week_date: date, prior_monday: date, prior_sunday: date) -> list[MetricSnapshot]:
    if not MISSIVE_TOKEN:
        return []

    headers = {
        "Authorization": f"Bearer {MISSIVE_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        org_id = _get_org_id(headers)

        # Discover team inboxes from recent conversations
        teams = _discover_teams(headers, org_id)
        if not teams:
            return []

        start_ts = int(datetime(prior_monday.year, prior_monday.month, prior_monday.day,
                                tzinfo=timezone.utc).timestamp())
        end_ts   = int(datetime(prior_sunday.year, prior_sunday.month, prior_sunday.day,
                                23, 59, 59, tzinfo=timezone.utc).timestamp())

        # Fetch per-team analytics in parallel
        reports = _fetch_reports_parallel(
            headers, org_id, start_ts, end_ts,
            list(teams.items()),  # filter_key defaults to "teams"
        )

        # Compute SLA% per team
        user_sla: dict[str, float] = {}
        for user_name, report in reports.items():
            sel     = report.get("reports", report).get("selected_period", {})
            tallies = sel.get("global", {}).get("totals", {}).get("tallies", {})
            frt     = tallies.get("first_reply_time_counts", [])
            if not frt:
                continue
            total = sum(i.get("v", 0) for i in frt)
            if total == 0:
                continue
            b24h = {"1m","2m","3m","4m","5m","10m","15m","30m","45m",
                    "1h","2h","3h","4h","6h","8h","10h","12h","24h"}
            within_24h = sum(i.get("v", 0) for i in frt if i.get("d") in b24h)
            user_sla[user_name] = round(within_24h / total * 100, 1)

        if not user_sla:
            return []

        # Overall SLA (weighted average across all users)
        overall = round(sum(user_sla.values()) / len(user_sla), 1)

        # Bottom 3 offenders (lowest SLA%)
        bottom3 = sorted(user_sla.items(), key=lambda x: x[1])[:3]
        detail_lines = [f"{name}: {pct}%" for name, pct in bottom3]

        return [MetricSnapshot(
            metric="sla_pct",
            category="Weekly KPI",
            source="Missive",
            value=overall,
            detail="Bottom 3 SLA%:\n" + "\n".join(detail_lines),
            status="OK" if overall >= 95 else ("Warning" if overall >= 80 else "Critical"),
            period_date=week_date,
            period_end=prior_sunday,
        )]

    except Exception as e:
        print(f"  [weekly] sla failed: {e}")
        alerts.error("weekly/sla", "metric not written", exc=e)
    return []


def _discover_teams(headers: dict, org_id: str, pages: int = 4) -> dict:
    """
    Fetch recent conversations to discover team inbox IDs.
    The Missive API returns a singular 'team' object (not 'teams' array) on
    each conversation. Returns {team_id: team_name}, excluding service/bot accounts.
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
            t = c.get("team")          # singular object, not an array
            if not t:
                continue
            tid  = t.get("id")
            name = t.get("name") or ""
            if tid and name and name not in SKIP_USER_NAMES:
                teams[tid] = name
        if len(convos) < 50:
            break
        oldest_ts = min(c.get("last_activity_at", 0) for c in convos)
        params = {"organization": org_id, "all": "true", "limit": 50, "until": oldest_ts}

    return teams


# ---------------------------------------------------------------------------
# Missive API helpers (mirrored from live.py)
# ---------------------------------------------------------------------------

def _get_org_id(headers):
    r = requests.get(f"{MISSIVE_BASE}/organizations", headers=headers, timeout=15)
    r.raise_for_status()
    return r.json()["organizations"][0]["id"]


def _submit_report(headers, org_id, start_ts, end_ts, filter_key, filter_id) -> str:
    payload = {"reports": {"organization": org_id, "start": start_ts, "end": end_ts,
                           "time_zone": "America/New_York", filter_key: [filter_id]}}
    r = requests.post(f"{MISSIVE_BASE}/analytics/reports", headers=headers, json=payload, timeout=30)
    if not r.ok:
        print(f"  [missive/analytics] 400 body: {r.text[:500]}")
    r.raise_for_status()
    return r.json()["reports"]["id"]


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
    submitted = {}
    for entity_id, entity_name in items:
        try:
            rid = _submit_report(headers, org_id, start_ts, end_ts, filter_key, entity_id)
            submitted[entity_name] = rid
        except Exception as e:
            print(f"  [missive] Submit failed for {entity_name}: {e}")
            alerts.error("weekly/missive", f"analytics report submit failed for {entity_name}", exc=e)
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
                alerts.error("weekly/missive", f"analytics report poll failed for {name}", exc=e)

    return results


def _util_status(pct: float) -> str:
    if pct >= BRM_TARGET_PCT:       return "OK"
    if pct >= BRM_TARGET_PCT - 15:  return "Warning"
    return "Critical"


def _assignment_status(pct: float) -> str:
    if pct < 70:  return "Critical"
    if pct < 85:  return "Warning"
    return "OK"
