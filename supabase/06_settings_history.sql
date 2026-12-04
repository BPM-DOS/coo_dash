-- 06_settings_history.sql
-- Applied 2026-12-04 as Supabase migration coo_metric_settings_and_history (project bpm-etl).
-- Kept as a record of exactly what ran. Not safe to re-run as is: the two "create policy"
-- lines fail once the policies exist (everything else is if-not-exists / create or replace,
-- and cron.schedule with a job name replaces that job).
--
-- Thresholds and history for the COO Dash and Maintenance KPIs pages, so they can stop reading
-- the Airtable COO Live / COO Weekly / COO Monthly tables:
--   coo.metric_settings  one row per metric and cadence: direction, warn_at, critical_at,
--                        score_field. Editing comes with the second Softr connection (next step).
--   coo.metric_values    weekly and monthly history, plus the live numbers only coo_dash can see.
--   coo.v_dash_live      what the live tiles read: the SQL metrics (public.coo_live_metrics())
--                        plus the newest coo_dash-fed live rows, graded with the live thresholds.
--   coo.v_dash_history   what the trend charts read, graded with the current thresholds (the
--                        dashboard always applied the newest levels to the whole history).
--   coo.save_weekly()    pg_cron coo-weekly-save, Mondays 11:05 UTC: last week's
--                        leasing_velocity and a wo_assigned_pct snapshot.
--   coo.save_monthly()   pg_cron coo-monthly-save, the 1st at 12:05 UTC: last month's
--                        owner_churn and uum_growth.
-- coo_dash adds the rest (next step): brm_utilization_pct, repeat_offenders, sla_pct weekly,
-- and inboxes_over_50 + brm_utilization_pct live.
--
-- Data copied in the same day (one-off, not part of this file):
--   coo.metric_settings  22 rows: the levels the dashboard showed on Dec 4 (the Airtable rows'
--                        Direction / Warn At / Critical At / Score Field), not the page-code
--                        defaults (Joe's call).
--   coo.metric_values    all of Airtable COO Weekly (107 rows; repeat_offenders had two
--                        identical rows for the week of 2026-08-17, the newer one was kept)
--                        and COO Monthly (14 rows); airtable_id = the record each came from.
--                        Checked by checksum against the Airtable data.
-- Dry runs (rolled back): save_weekly('2026-11-23') gave leasing_velocity 93.5 days / 2 leases
-- and save_monthly('2026-11-01') owner_churn 31 / 7.95%, both equal to the Airtable rows.
-- wo_assigned_pct before December uses the old definition (all melds, ~45%); from the first
-- Supabase save (Mon Dec 7, week of Nov 30) it is open melds only (~80%), so the chart steps
-- up there.

-- COO metric thresholds and history in Supabase (step 3 of moving the COO Dash and
-- Maintenance KPIs pages off Airtable). Joe, Dec 4: one settings table, one row per metric
-- and cadence (no automations, no linked records), seeded with the levels the dashboard shows
-- today; history in its own table. The pages read the two views at the bottom through the
-- softr_reader connection; threshold editing comes with the second connection (step 4).

-- Thresholds: one row per metric and cadence. Same meaning as the Airtable fields
-- Direction / Warn At / Critical At / Score Field on the COO Live, Weekly and Monthly tables.
create table if not exists coo.metric_settings (
  key          text not null,
  cadence      text not null check (cadence in ('live', 'weekly', 'monthly')),
  direction    text check (direction in ('low', 'high')),
  warn_at      numeric,
  critical_at  numeric,
  score_field  text not null default 'value' check (score_field in ('value', 'secondary')),
  updated_at   timestamptz not null default now(),
  updated_by   text,
  primary key (key, cadence)
);
comment on table coo.metric_settings is
  'COO Dash / Maintenance KPIs thresholds (owner: Joe), one row per metric and cadence. direction low = lower is better (Critical when value >= critical_at, else Warning when value >= warn_at); high = higher is better (Critical when value < critical_at, else Warning when value < warn_at). score_field secondary grades secondary_value instead of value. Seeded Dec 4 from the levels the dashboard showed (Airtable COO tables).';

-- History, plus the live numbers only coo_dash can see (Missive, Rippling).
create table if not exists coo.metric_values (
  key              text not null,
  cadence          text not null check (cadence in ('live', 'weekly', 'monthly')),
  period_start     date not null,
  period_end       date,
  value            numeric,
  secondary_value  numeric,
  value_text       text,
  detail           text,
  target           numeric,
  status           text,
  source           text,
  recorded_at      timestamptz not null default now(),
  airtable_id      text,
  primary key (key, cadence, period_start)
);
comment on table coo.metric_values is
  'COO metric values by period: weekly (period_start = Monday), monthly (period_start = the 1st) and live numbers that only coo_dash can see (period_start = the ET day, newest wins). status is what the source wrote; the pages score with coo.metric_settings. airtable_id = the COO Weekly/Monthly row a pre-Dec 2026 value was copied from.';

alter table coo.metric_settings enable row level security;
alter table coo.metric_values enable row level security;
create policy softr_reader_read on coo.metric_settings for select to softr_reader using (true);
create policy softr_reader_read on coo.metric_values for select to softr_reader using (true);
grant select on coo.metric_settings, coo.metric_values to softr_reader;

-- The dashboard's grading rule (coo-dash statusFromThresholds / the Airtable Scored Status formula).
create or replace function coo.score_status(v numeric, dir text, warn numeric, crit numeric)
returns text
language sql immutable
set search_path = ''
as $$
  select case
    when v is null or dir is null or warn is null then null
    when dir = 'low'  then case when crit is not null and v >= crit then 'Critical' when v >= warn then 'Warning' else 'OK' end
    when dir = 'high' then case when crit is not null and v <  crit then 'Critical' when v <  warn then 'Warning' else 'OK' end
  end
$$;

-- Live metrics for the pages: computed in SQL (public.coo_live_metrics(), which runs as its
-- owner because softr_reader can't reach the Atlas work schema) plus the newest coo_dash-fed
-- live numbers, graded with the live thresholds.
grant execute on function public.coo_live_metrics() to softr_reader;

create or replace view coo.v_dash_live as
with sql_live as (
  select v.key, v.value, v.secondary_value, v.value_text, v.detail,
         null::numeric as target, 'Supabase'::text as source, now() as updated_at, v.status as source_status
  from public.coo_live_metrics() v
),
fed as (
  select distinct on (m.key)
         m.key, m.value, m.secondary_value, m.value_text, m.detail,
         m.target, m.source, m.recorded_at as updated_at, m.status as source_status
  from coo.metric_values m
  where m.cadence = 'live' and m.key not in (select s.key from sql_live s)
  order by m.key, m.period_start desc, m.recorded_at desc
),
all_live as (
  select * from sql_live
  union all
  select * from fed
)
select a.key, a.value, a.secondary_value, a.value_text, a.detail, a.target, a.source, a.updated_at,
       a.source_status, st.direction, st.warn_at, st.critical_at, coalesce(st.score_field, 'value') as score_field,
       case when st.score_field = 'secondary' then a.secondary_value else a.value end as scored_value,
       coo.score_status(case when st.score_field = 'secondary' then a.secondary_value else a.value end,
                        st.direction, st.warn_at, st.critical_at) as scored_status
from all_live a
left join coo.metric_settings st on st.key = a.key and st.cadence = 'live';

comment on view coo.v_dash_live is
  'Live COO metrics for the COO Dash / Maintenance KPIs pages: SQL metrics (coo.v_live) plus the newest coo_dash-fed live numbers (coo.metric_values), graded with coo.metric_settings (cadence live). Read by Softr (softr_reader).';

create or replace view coo.v_dash_history as
select m.key, m.cadence, m.period_start, m.period_end, m.value, m.secondary_value, m.value_text,
       m.detail, m.target, m.source, m.recorded_at, m.status as source_status,
       st.direction, st.warn_at, st.critical_at, coalesce(st.score_field, 'value') as score_field,
       case when st.score_field = 'secondary' then m.secondary_value else m.value end as scored_value,
       coo.score_status(case when st.score_field = 'secondary' then m.secondary_value else m.value end,
                        st.direction, st.warn_at, st.critical_at) as scored_status
from coo.metric_values m
left join coo.metric_settings st on st.key = m.key and st.cadence = m.cadence
where m.cadence in ('weekly', 'monthly');

comment on view coo.v_dash_history is
  'Weekly and monthly COO metric history for the pages, graded with the current coo.metric_settings (the dashboard always applied the newest thresholds to the whole history). Read by Softr (softr_reader).';

grant select on coo.v_dash_live, coo.v_dash_history to softr_reader;

-- Scheduled saves of the weekly and monthly metrics Supabase computes itself. coo_dash adds
-- the ones it computes (BRM utilization, repeat offenders, Missive SLA).
create or replace function coo.save_weekly(p_week_of date default null)
returns integer
language plpgsql security definer
set search_path = ''
as $$
declare
  w date := coalesce(p_week_of, date_trunc('week', now() at time zone 'America/New_York')::date - 7);
  n integer;
begin
  insert into coo.metric_values as t (key, cadence, period_start, period_end, value, secondary_value,
                                      value_text, detail, status, source)
  select v.key, 'weekly', v.week_of, v.week_end, v.value, v.secondary_value, v.value_text, v.detail, v.status, 'Supabase'
  from coo.v_weekly_leasing_velocity v
  where v.week_of = w
  union all
  select l.key, 'weekly', w, w + 6, l.value, l.secondary_value, l.value_text, l.detail, l.status, 'Supabase'
  from coo.v_live l
  where l.key = 'wo_assigned_pct'
  on conflict (key, cadence, period_start) do update
    set period_end = excluded.period_end, value = excluded.value, secondary_value = excluded.secondary_value,
        value_text = excluded.value_text, detail = excluded.detail, status = excluded.status,
        source = excluded.source, recorded_at = now();
  get diagnostics n = row_count;
  return n;
end
$$;

create or replace function coo.save_monthly(p_month_start date default null)
returns integer
language plpgsql security definer
set search_path = ''
as $$
declare
  m date := coalesce(p_month_start, (date_trunc('month', now() at time zone 'America/New_York') - interval '1 month')::date);
  n integer;
begin
  insert into coo.metric_values as t (key, cadence, period_start, period_end, value, secondary_value,
                                      value_text, detail, target, status, source)
  select x.key, 'monthly', x.month_start, (x.month_start + interval '1 month' - interval '1 day')::date,
         x.value, x.secondary_value, x.value_text, x.detail, x.target, x.status, 'Supabase'
  from coo.monthly_metrics(m) x
  on conflict (key, cadence, period_start) do update
    set period_end = excluded.period_end, value = excluded.value, secondary_value = excluded.secondary_value,
        value_text = excluded.value_text, detail = excluded.detail, target = excluded.target,
        status = excluded.status, source = excluded.source, recorded_at = now();
  get diagnostics n = row_count;
  return n;
end
$$;

revoke all on function coo.save_weekly(date) from public, anon, authenticated;
revoke all on function coo.save_monthly(date) from public, anon, authenticated;
comment on function coo.save_weekly(date) is
  'Saves the SQL-computed weekly COO metrics (leasing_velocity, wo_assigned_pct) for the week starting p_week_of (default: last week) into coo.metric_values. pg_cron job coo-weekly-save, Mondays.';
comment on function coo.save_monthly(date) is
  'Saves owner_churn and uum_growth for the month starting p_month_start (default: last month) into coo.metric_values. pg_cron job coo-monthly-save, on the 1st.';

-- Mondays 11:05 UTC (6:05 AM EST / 7:05 AM EDT) and the 1st at 12:05 UTC.
select cron.schedule('coo-weekly-save', '5 11 * * 1', 'select coo.save_weekly()');
select cron.schedule('coo-monthly-save', '5 12 1 * *', 'select coo.save_monthly()');
