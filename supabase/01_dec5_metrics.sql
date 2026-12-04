-- 01_dec5_metrics.sql
-- Applied 2026-12-03 as two Supabase migrations (project bpm-etl): coo_foundation_dec5_metrics,
-- then coo_repeat_offender_inputs. Kept as a record of exactly what ran; safe to re-run
-- (create schema if not exists / create or replace / revoke / grant).
--
-- First step of moving the COO Dash and Maintenance KPIs to Supabase. These are the metrics
-- whose Airtable inputs stop updating at Jeremy's Dec 5 switch: past_due_tasks, the four live
-- touchpoint metrics, weekly leasing_velocity, and repeat_offenders' inputs. coo_dash reads
-- them through the service-role-only functions public.coo_live_metrics(),
-- public.coo_weekly_metrics(date), public.coo_touchpoints_since(date) and
-- public.coo_vendor_names(), and keeps writing the COO Airtable tables until the pages move.
-- Checked on Dec 3 against the COO Live / Weekly tables: past_due_tasks 65 = 65; errors 0 new /
-- 6 open; new escalations 0; untouched escalations 1 (1 without a reviewer); repeat errors 0;
-- leasing velocity equal for 11 of the last 12 weeks (the week of Oct 19 had a cycle edited
-- after Airtable's snapshot); repeat_offenders inputs reproduce the week of Nov 23 (1: Alex Ayala).
-- Depends on Atlas objects (read only): work.tasks, work.due_bucket(), work.touchpoint_tracker_live,
-- people.staff, leasing.lease_up_cycles.

-- ---- Migration coo_foundation_dec5_metrics -------------------------------------------

-- COO Dash / Maintenance KPIs metrics in Supabase, part 1.
-- The coo schema holds the metric definitions as SQL. First the metrics whose Airtable
-- inputs stop updating at Jeremy's Dec 5 switch: past-due tasks (Ops Hub Tasks), the four
-- live touchpoint metrics (Touchpoint Tracker) and weekly leasing velocity (Lease-Up Cycles).
-- Same rules as coo_dash collectors/live.py, touchpoint.py and weekly.py.
-- coo_dash reads them through two service-role-only functions in public and keeps writing
-- the COO Airtable tables until the pages move to Supabase.

create schema if not exists coo;
comment on schema coo is
  'COO Dash and Maintenance KPIs metrics (owner: Joe). Definitions live here as SQL; coo_dash only feeds the numbers Supabase cannot see (Missive, Rippling).';
revoke all on schema coo from public;

-- Business-hours clock start, same rule as coo_dash effective_biz_start:
-- inside Mon-Fri 9am-5pm ET -> unchanged; before 9am on a weekday -> 9am that day;
-- after 5pm or on a weekend -> 9am ET on the next business day.
create or replace function coo.biz_start(ts timestamptz)
returns timestamptz
language sql stable
set search_path = ''
as $$
  select case
    when ts is null then null
    when extract(isodow from l) <= 5 and extract(hour from l) >= 9 and extract(hour from l) < 17 then ts
    when extract(isodow from l) <= 5 and extract(hour from l) < 9
      then (date_trunc('day', l) + interval '9 hours') at time zone 'America/New_York'
    else (date_trunc('day', l) + interval '9 hours'
          + case extract(isodow from l)::int when 5 then interval '3 days' when 6 then interval '2 days' else interval '1 day' end)
         at time zone 'America/New_York'
  end
  from (select ts at time zone 'America/New_York' as l) x
$$;
comment on function coo.biz_start(timestamptz) is
  'Start of the business-hours clock for a timestamp (Mon-Fri 9-5 ET), same rule as coo_dash effective_biz_start.';

-- Newline list for a metric's detail text, capped like coo_dash (DETAIL_CAP).
create or replace function coo.detail_list(labels text[], cap integer default 30)
returns text
language sql immutable
set search_path = ''
as $$
  select case
    when coalesce(cardinality(labels), 0) = 0 then null
    else array_to_string(labels[1:cap], E'\n')
         || case when cardinality(labels) > cap
                 then E'\n… and ' || (cardinality(labels) - cap)::text || ' more' else '' end
  end
$$;

-- Live metrics computed in SQL (more join here as they move off Airtable).
create or replace view coo.v_live as
with clock as (
  select now() as ts, (now() at time zone 'America/New_York')::date as today
),
past_due as (
  -- live.py _execution: Ops Hub Task Due = Past Due, not Complete / N/A / Project Cancelled
  select count(*)::numeric as n
  from work.tasks t
  where work.due_bucket(t.status, t.waiting_on, t.target_date) = 'Past Due'
    and coalesce(t.status, '') not in ('Complete', 'N/A', 'Project Cancelled')
),
tp as (
  -- touchpoint.py: the first category decides (Airtable returned Category as a list)
  select x.id, x.summary, x.incident_date, x.severity, x.involved_parties,
         coalesce(x.response_types, '{}'::text[]) as response_types,
         coalesce(cardinality(x.assigned_reviewer_ids), 0) > 0 as has_reviewer,
         coalesce(x.last_activity_at, x.status_changed_at) as last_touch,
         lower(replace(coalesce(x.categories[1], ''), ' ', '_')) as cat1,
         x.status in ('New', 'Under Review', 'In Progress') as is_open,
         (select string_agg(s.staff_member, ', ' order by s.staff_member)
            from people.staff s where s.id = any(x.involved_staff_ids)) as staff_names
  from work.touchpoint_tracker_live x
),
errors as (
  select tp.*, tp.incident_date in (c.today, c.today - 1) as is_new,
         coalesce(tp.summary, tp.id) || coalesce(' — ' || tp.staff_names, '') as label
  from tp, clock c
  where tp.is_open and tp.cat1 in ('staff_error', 'vendor_error')
),
esc as (
  select tp.*, tp.incident_date in (c.today, c.today - 1) as is_new,
         not tp.has_reviewer as no_reviewer,
         coalesce(tp.has_reviewer and coo.biz_start(tp.last_touch) < c.ts - interval '48 hours', false) as is_stale,
         coalesce(tp.summary, tp.id) || coalesce(' — ' || nullif(btrim(tp.involved_parties), ''), '') as label
  from tp, clock c
  where tp.is_open
    and ((tp.cat1 in ('owner_concern', 'resident_concern') and tp.severity in ('High', 'Medium'))
         or 'Escalation' = any(tp.response_types))
),
rep as (
  -- error categories with 2+ incidents in the last 7 days (any status)
  select tp.cat1, count(*) as n
  from tp, clock c
  where tp.cat1 in ('staff_error', 'vendor_error') and tp.incident_date >= c.today - 7
  group by tp.cat1
  having count(*) >= 2
)
select 'past_due_tasks'::text as key,
       p.n as value, null::numeric as secondary_value, null::text as value_text, null::text as detail,
       case when p.n >= 15 then 'Critical' when p.n >= 5 then 'Warning' else 'OK' end as status
from past_due p
union all
select 'errors_yesterday',
       (count(*) filter (where e.is_new))::numeric, count(*)::numeric,
       case when count(*) filter (where e.is_new) > 0
              then (count(*) filter (where e.is_new))::text || ' new yesterday (' || count(*)::text || ' open total)'
            when count(*) > 0 then count(*)::text || ' open total' end,
       coo.detail_list(array_agg(e.label order by e.incident_date desc nulls last, e.id)),
       case when count(*) filter (where e.is_new) > 0 then 'Critical' when count(*) > 0 then 'Warning' else 'OK' end
from errors e
union all
select 'new_escalations_today',
       (count(*) filter (where s.is_new))::numeric, null, null,
       coo.detail_list(array_agg(s.label order by s.incident_date desc nulls last, s.id) filter (where s.is_new)),
       case when count(*) filter (where s.is_new) > 0 then 'Critical' else 'OK' end
from esc s
union all
select 'escalations_untouched_48h',
       (count(*) filter (where s.no_reviewer or s.is_stale))::numeric,
       (count(*) filter (where s.no_reviewer))::numeric, null,
       coo.detail_list(array_agg(s.label order by s.no_reviewer, s.incident_date desc nulls last, s.id) filter (where s.no_reviewer or s.is_stale)),
       case when count(*) filter (where s.no_reviewer or s.is_stale) >= 3 then 'Critical'
            when count(*) filter (where s.no_reviewer or s.is_stale) >= 1 then 'Warning' else 'OK' end
from esc s
union all
select 'repeat_errors',
       count(*)::numeric, null, null,
       coo.detail_list(array_agg(r.cat1 || ': ' || r.n::text || ' in last 7d' order by r.cat1)),
       case when count(*) >= 2 then 'Critical' when count(*) >= 1 then 'Warning' else 'OK' end
from rep r;

comment on view coo.v_live is
  'Live COO metrics computed in SQL: past_due_tasks (work.tasks), errors_yesterday, new_escalations_today, escalations_untouched_48h, repeat_errors (work.touchpoint_tracker_live). Same rules as coo_dash live.py and touchpoint.py.';

-- Weekly leasing velocity: average days from activation to the Leased outcome for cycles
-- that closed in the week (Mon-Sun), same as weekly.py _leasing_velocity.
create or replace view coo.v_weekly_leasing_velocity as
with weeks as (
  select gs::date as week_of, gs::date + 6 as week_end
  from generate_series(date '2025-06-02',
                       date_trunc('week', now() at time zone 'America/New_York')::date - 7,
                       interval '7 days') gs
),
c as (
  select w.week_of, l.id,
         l.outcome_date - (l.date_activated at time zone 'UTC')::date as days
  from weeks w
  join leasing.lease_up_cycles l
    on l.outcome = 'Leased' and l.outcome_date between w.week_of and w.week_end
),
agg as (
  select w.week_of, w.week_end,
         count(c.id) as leases,
         count(c.days) filter (where c.days between 0 and 365) as timed,
         round(avg(c.days) filter (where c.days between 0 and 365), 1) as avg_days
  from weeks w
  left join c on c.week_of = w.week_of
  group by w.week_of, w.week_end
)
select 'leasing_velocity'::text as key, week_of, week_end,
       coalesce(avg_days, 0) as value,
       leases::numeric as secondary_value,
       case when leases = 0 then '0 leases closed this week'
            when timed = 0 then leases::text || ' lease(s) closed; no Date Activated found'
            else avg_days::text || 'd avg (' || leases::text || ' lease(s))' end as value_text,
       null::text as detail,
       case when leases = 0 then 'OK'
            when timed = 0 then 'Warning'
            when avg_days <= 14 then 'OK'
            when avg_days <= 30 then 'Warning'
            else 'Critical' end as status
from agg;

comment on view coo.v_weekly_leasing_velocity is
  'Weekly leasing velocity: average days from Date Activated to the Leased outcome for cycles closed that week (Mon-Sun), with the number of leases. Same rule as coo_dash weekly.py. Source: Atlas leasing.lease_up_cycles.';

-- coo_dash reads these through the REST API with the service key.
create or replace function public.coo_live_metrics()
returns setof coo.v_live
language sql stable security definer
set search_path = ''
as $$ select * from coo.v_live $$;

create or replace function public.coo_weekly_metrics(p_week_of date)
returns table (key text, week_of date, week_end date, value numeric, secondary_value numeric,
               value_text text, detail text, status text)
language sql stable security definer
set search_path = ''
as $$
  select v.key, v.week_of, v.week_end, v.value, v.secondary_value, v.value_text, v.detail, v.status
  from coo.v_weekly_leasing_velocity v
  where v.week_of = p_week_of
$$;

revoke all on function public.coo_live_metrics() from public, anon, authenticated;
revoke all on function public.coo_weekly_metrics(date) from public, anon, authenticated;
grant execute on function public.coo_live_metrics() to service_role;
grant execute on function public.coo_weekly_metrics(date) to service_role;

comment on function public.coo_live_metrics() is
  'For coo_dash (service role only): the live COO metrics computed in coo.v_live.';
comment on function public.coo_weekly_metrics(date) is
  'For coo_dash (service role only): the weekly COO metrics computed in SQL for the week starting p_week_of (a Monday).';

-- ---- Migration coo_repeat_offender_inputs --------------------------------------------

-- Inputs for coo_dash's weekly repeat_offenders metric, which keeps its fuzzy vendor-name
-- matching in Python: recent touchpoints (Atlas) and active PropertyMeld vendor names (ETL).
create or replace function public.coo_touchpoints_since(p_since date)
returns table (id text, cat1 text, incident_date date, staff_names text[], involved_parties text)
language sql stable security definer
set search_path = ''
as $$
  select x.id,
         lower(replace(coalesce(x.categories[1], ''), ' ', '_')) as cat1,
         x.incident_date,
         coalesce((select array_agg(s.staff_member order by s.staff_member)
                     from people.staff s where s.id = any(x.involved_staff_ids)), '{}'::text[]) as staff_names,
         x.involved_parties
  from work.touchpoint_tracker_live x
  where x.incident_date > p_since
$$;

create or replace function public.coo_vendor_names()
returns setof text
language sql stable security definer
set search_path = ''
as $$
  select btrim(v.vendor_name)
  from public.vendors v
  where v.is_active and nullif(btrim(v.vendor_name), '') is not null
$$;

revoke all on function public.coo_touchpoints_since(date) from public, anon, authenticated;
revoke all on function public.coo_vendor_names() from public, anon, authenticated;
grant execute on function public.coo_touchpoints_since(date) to service_role;
grant execute on function public.coo_vendor_names() to service_role;

comment on function public.coo_touchpoints_since(date) is
  'For coo_dash (service role only): touchpoints with an incident after p_since, first category normalized, involved staff names. Feeds repeat_offenders.';
comment on function public.coo_vendor_names() is
  'For coo_dash (service role only): active PropertyMeld vendor names (public.vendors) for repeat_offenders vendor matching.';
