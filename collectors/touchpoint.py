"""
collectors/touchpoint.py

Metrics from the Touchpoint Tracker. Since the Dec 5 Atlas switch the data is
Atlas work.touchpoint_tracker in Supabase: the live metrics are computed there
(coo.v_live) and repeat_offenders reads it through public.coo_touchpoints_since.

Live metrics (collect_live):
  - errors_yesterday        : Open staff_error + vendor_error records (value=yesterday's new,
                              secondary=total backlog)
  - new_escalations_today   : High/Medium-severity owner/resident concerns from today or yesterday
  - escalations_untouched   : Open High/Medium-severity owner/resident with no activity in 48
                              biz-hours OR no Assigned Reviewer
  - repeat_errors           : Error categories with 2+ incidents in the last 7 days

Weekly metric (collect_weekly):
  - repeat_offenders        : Entities (staff, vendors, owners, residents) appearing in
                              2+ records within 7 days OR 3+ records within 90 days.
                              Skips process_failure (no reliable entity to track).

Category mapping (Airtable stores Title Case, we normalize):
  "Process Failure" → process_failure   (excluded from repeat offenders)
  "Staff Error"     → staff_error       → entity: Involved Staff linked records
  "Vendor Error"    → vendor_error      → entity: Involved Parties text + fuzzy match vs Vendors (Spine)
  "Owner Concern"   → owner_concern     → entity: Involved Parties text
  "Resident Concern"→ resident_concern  → entity: Involved Parties text

Escalation signal:
  Severity IN ("High", "Medium") AND Category IN (owner_concern, resident_concern)
  OR Response Type includes "Escalation" (once that choice is added to the field)

"Not touched" signal (in priority order):
  1. Last Activity Date rollup field (if created by user in Airtable)
  2. Status Last Modified formula field (fallback)
  3. Also separately flag: Assigned Reviewer is blank
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from datetime import datetime, timezone, timedelta, date
from difflib import get_close_matches


try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

from airtable_writer import MetricSnapshot
import alerts
import supabase_writer


BPM_BASE_ID = os.environ.get("BPM_BASE_ID", "apprp203tCiyHl6Dw")
AFP_BASE_ID = os.environ.get("AFP_BASE_ID", "appg8MZ0eQP6CFyfZ")
TT_TABLE    = "tbl1FAj8ZRUlr3tJY"

ET = ZoneInfo("America/New_York")
BIZ_START, BIZ_END = 9, 17

OPEN_STATUSES          = {"New", "Under Review", "In Progress"}
ERROR_CATEGORIES       = {"staff_error", "vendor_error"}
ESCALATION_CATEGORIES  = {"owner_concern", "resident_concern"}
ESCALATION_SEVERITIES  = {"High", "Medium"}
ESCALATION_RESP_TYPES  = {"Escalation"}

REPEAT_MIN_7D  = 2
REPEAT_MIN_90D = 3
DETAIL_CAP     = 30

VENDOR_MATCH_CUTOFF = 0.75  # fuzzy match threshold for vendor name matching


# ---------------------------------------------------------------------------
# Business hours helper (self-contained — mirrors live.py)
# ---------------------------------------------------------------------------

def _effective_biz_start(dt: datetime) -> datetime | None:
    if dt is None:
        return None
    dt_et = dt.astimezone(ET)
    weekday, hour = dt_et.weekday(), dt_et.hour
    if weekday < 5 and BIZ_START <= hour < BIZ_END:
        return dt_et
    d = dt_et.date()
    if weekday < 5 and hour < BIZ_START:
        return datetime(d.year, d.month, d.day, BIZ_START, 0, 0, tzinfo=ET)
    if weekday == 4:   days_fwd = 3
    elif weekday == 5: days_fwd = 2
    elif weekday == 6: days_fwd = 1
    else:              days_fwd = 1
    nb = d + timedelta(days=days_fwd)
    return datetime(nb.year, nb.month, nb.day, BIZ_START, 0, 0, tzinfo=ET)


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return None


def _normalize_category(raw) -> str:
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    if isinstance(raw, dict):
        raw = raw.get("name", "")
    return (raw or "").lower().replace(" ", "_")


def _is_escalation(f: dict) -> bool:
    """True if this record is an escalation by severity or response type."""
    cat      = _normalize_category(f.get("Category") or "")
    severity = (f.get("Severity", {}).get("name", "") if isinstance(f.get("Severity"), dict) else f.get("Severity") or "").strip()
    resp     = {(r.get("name", "") if isinstance(r, dict) else r) for r in (f.get("Response Type") or [])}
    return (
        (cat in ESCALATION_CATEGORIES and severity in ESCALATION_SEVERITIES)
        or bool(resp & ESCALATION_RESP_TYPES)
    )


def _last_touched_dt(f: dict) -> datetime | None:
    """Try Last Activity Date rollup first, fall back to Status Last Modified."""
    raw = f.get("Last Activity Date") or f.get("Status Last Modified")
    return _parse_dt(raw)


# ---------------------------------------------------------------------------
# Live metrics
# ---------------------------------------------------------------------------

def _num(v):
    return None if v is None else float(v)


def collect_live(api_key: str) -> list[MetricSnapshot]:
    """The four live touchpoint metrics, computed in Supabase coo.v_live with the
    same rules as before (open = New / Under Review / In Progress, first category,
    escalations, 48 business-hour staleness, 2+ errors per category in 7 days)."""
    rows = supabase_writer.rpc("coo_live_metrics", label="touchpoint/live")
    if rows is None:
        return []
    by_key = {r.get("key"): r for r in rows}
    out: list[MetricSnapshot] = []
    for metric, category in (
        ("errors_yesterday", "Errors"),
        ("new_escalations_today", "Active Fires"),
        ("escalations_untouched_48h", "Active Fires"),
        ("repeat_errors", "Active Fires"),
    ):
        r = by_key.get(metric)
        if r is None:
            continue
        out.append(MetricSnapshot(
            metric=metric,
            category=category,
            source="Supabase",
            value=_num(r.get("value")),
            secondary_value=_num(r.get("secondary_value")),
            value_text=r.get("value_text"),
            detail=r.get("detail"),
            status=r.get("status"),
        ))
    return out


# ---------------------------------------------------------------------------
# Weekly metric — Repeat Offenders
# ---------------------------------------------------------------------------

def collect_weekly(api_key: str) -> list[MetricSnapshot]:
    bpm_key  = api_key
    afp_key  = os.environ.get("AFP_API_KEY") or api_key

    now       = datetime.now(timezone.utc)
    cutoff_7  = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    cutoff_90 = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    # Anchor Data From/Data To to the same prior Mon-Sun window as
    # collectors/weekly.py, so this metric lines up with the other 4 weekly
    # KPIs from the same run regardless of which day the script executes.
    # (The 7d/90d lookbacks used for flagging below are separate from this
    # display window.)
    days_since_monday = now.weekday()
    week_date = (now - timedelta(days=days_since_monday + 7)).date()
    week_end  = week_date + timedelta(days=6)

    # Touchpoints from the last 90 days: Atlas work.touchpoint_tracker in Supabase
    # (the Airtable Touchpoint Tracker stops updating at the Dec 5 switch)
    records = supabase_writer.rpc("coo_touchpoints_since", {"p_since": cutoff_90},
                                  label="touchpoint/repeat_offenders")
    if records is None:
        return []

    # Active PropertyMeld vendor names for fuzzy matching
    vendor_names = _load_vendor_names(afp_key)

    # Collect (entity_key, category, date_str) tuples
    incidents: list[tuple[str, str, str]] = []

    for rec in records:
        cat      = rec.get("cat1") or ""
        date_str = rec.get("incident_date") or ""

        if not date_str or cat == "process_failure":
            continue

        entities = _extract_entities(rec, cat, vendor_names, bpm_key)
        for entity in entities:
            incidents.append((entity, cat, date_str))

    # Count per entity: 7d and 90d windows
    counts_7:  dict[str, int] = defaultdict(int)
    counts_90: dict[str, int] = defaultdict(int)

    for entity, cat, date_str in incidents:
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            continue
        key = f"{entity} ({cat})"
        if d >= date.fromisoformat(cutoff_7):
            counts_7[key] += 1
        counts_90[key] += 1

    # Apply thresholds: 2+ in 7d OR 3+ in 90d
    flagged: dict[str, str] = {}
    for key, cnt_90 in counts_90.items():
        cnt_7 = counts_7.get(key, 0)
        if cnt_7 >= REPEAT_MIN_7D:
            flagged[key] = f"{key}: {cnt_7}x in 7d"
        elif cnt_90 >= REPEAT_MIN_90D:
            flagged[key] = f"{key}: {cnt_90}x in 90d"

    detail_lines = sorted(flagged.values())

    return [MetricSnapshot(
        metric="repeat_offenders",
        category="Errors",
        source="Supabase",
        value=float(len(flagged)),
        detail="\n".join(detail_lines[:DETAIL_CAP]) if detail_lines else None,
        status=_threshold(len(flagged), warn=1, critical=3),
        period_date=week_date,
        period_end=week_end,
    )]


# ---------------------------------------------------------------------------
# Entity extraction helpers
# ---------------------------------------------------------------------------

def _extract_entities(f: dict, cat: str, vendor_names: list[str], api_key: str) -> list[str]:
    """Return a list of entity identifiers for a TT record based on its category."""
    entities = []

    if cat == "staff_error":
        # Involved staff names (list of strings)
        staff_name_raw = f.get("staff_names") or []
        if isinstance(staff_name_raw, str):
            staff_name_raw = [staff_name_raw]
        for name in staff_name_raw:
            name = str(name).strip()
            if name:
                entities.append(name)

    elif cat == "vendor_error":
        # Fuzzy match Involved Parties text against known vendor names
        raw = (f.get("involved_parties") or "").strip()
        if raw and vendor_names:
            matched = get_close_matches(raw, vendor_names, n=1, cutoff=VENDOR_MATCH_CUTOFF)
            entities.append(matched[0] if matched else raw)
        elif raw:
            entities.append(raw)

    elif cat in ("owner_concern", "resident_concern"):
        # Use Involved Parties free text (normalize whitespace)
        raw = (f.get("involved_parties") or "").strip()
        if raw:
            # Normalize: lowercase, collapse whitespace
            normalized = re.sub(r"\s+", " ", raw.lower()).strip()
            entities.append(normalized)

    return entities


def _load_vendor_names(afp_key: str) -> list[str]:
    """Active PropertyMeld vendor names (Supabase public.vendors, from the ETL) for fuzzy matching."""
    names = supabase_writer.rpc("coo_vendor_names", label="touchpoint/vendor_names")
    if names is None:
        print("  [touchpoint] Could not load vendor names - vendor matching ran without them")
        return []
    return [str(n).strip() for n in names if n and str(n).strip()]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _threshold(value: float, warn: float, critical: float) -> str:
    if value >= critical: return "Critical"
    if value >= warn:     return "Warning"
    return "OK"
