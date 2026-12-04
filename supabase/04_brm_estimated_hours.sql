-- 04_brm_estimated_hours.sql
-- Applied 2026-12-04 as one Supabase migration (project bpm-etl): coo_brm_estimated_hours.
-- Kept as a record of exactly what ran; safe to re-run (create table if not exists /
-- insert ... on conflict do nothing / create or replace / revoke / grant).
--
-- Tech Utilization's estimated hours now come from Supabase, so coo_dash no longer reads the
-- Airtable Work Logs table. coo_dash calls public.coo_brm_estimated_hours(from, to) for the
-- daily utilization (collectors/utilization.py) and the weekly brm_utilization_pct
-- (collectors/weekly.py).
-- Checked on Dec 4: the estimate rule matches Airtable's EstimatedBillableHours on 300 of 300
-- melds; Nov 17 per-tech hours equal Airtable's Allocated Estimated Billable Hours (Alex Kramer
-- 6.76, Donnie Bowers 6.56); the week of Nov 23 equals the COO Weekly row (27.18 h, 22.65%).
-- Older Util_Rate_Daily snapshots can differ a little, because a meld's later work logs change
-- how its estimate is split across logs.

-- ---- Migration coo_brm_estimated_hours --------------------------------------------------

-- BRM tech utilization inputs in Supabase: each work log's share of its meld's estimated
-- billable hours, so coo_dash stops reading Airtable Work Logs (Appfolio Database base
-- retires Jan 1). Same rules as the Airtable fields:
--   Melds (Spine) EstimatedBillableHours = ROUND(MAX(1, CEILING(total logged hours, 0.25)), 1)
--     (checked on 300 of 300 melds on Dec 4)
--   Work Logs Allocated Estimated Billable Hours = hours / meld total hours * meld estimate
--   Work Logs TechName = agent 56812 Donnie Bowers, 56847 Alex Kramer, 63453 Robert Estep,
--     anyone else Other (now the coo.brm_techs table instead of a formula)
--   work date = the UTC date of CheckIn, like the Airtable DATETIME_FORMAT field.

create table if not exists coo.brm_techs (
  agent_id    text primary key,
  tech_name   text not null,
  note        text,
  updated_at  timestamptz not null default now()
);
comment on table coo.brm_techs is
  'BRM techs whose PropertyMeld work logs count toward Tech Utilization (owner: Joe). tech_name must match the name in the Rippling hours email. Replaces the Airtable Work Logs TechName formula.';
alter table coo.brm_techs enable row level security;
insert into coo.brm_techs (agent_id, tech_name) values
  ('56812', 'Donnie Bowers'),
  ('56847', 'Alex Kramer'),
  ('63453', 'Robert Estep')
on conflict (agent_id) do nothing;

create or replace view coo.v_work_log_allocation as
with tot as (
  select w.meld_external_id, sum(w.hours) as total_hours
  from public.work_logs w
  where w.meld_external_id is not null
  group by w.meld_external_id
),
est as (
  select t.meld_external_id, t.total_hours,
         round(greatest(1, ceil(t.total_hours * 4) / 4), 1) as meld_estimated_hours
  from tot t
)
select wl.external_id, wl.meld_external_id, wl.agent_id,
       coalesce(bt.tech_name, 'Other') as tech_name,
       wl.check_in,
       (wl.check_in at time zone 'UTC')::date as work_date,
       wl.hours,
       e.total_hours as meld_total_hours,
       e.meld_estimated_hours,
       case when e.total_hours > 0 then wl.hours / e.total_hours * e.meld_estimated_hours end as allocated_estimated_hours
from public.work_logs wl
left join est e on e.meld_external_id = wl.meld_external_id
left join coo.brm_techs bt on bt.agent_id = wl.agent_id;

comment on view coo.v_work_log_allocation is
  'Each PropertyMeld work log with its share of the meld''s estimated billable hours (hours / meld total hours * ROUND(MAX(1, CEILING(meld total hours, 0.25)), 1)). Same rule as the Airtable Work Logs field Allocated Estimated Billable Hours. Source: ETL public.work_logs.';

-- coo_dash reads this through the REST API with the service key: estimated and logged
-- hours per tech per work date for work logs checked in at or after p_from and before p_to.
create or replace function public.coo_brm_estimated_hours(p_from timestamptz, p_to timestamptz)
returns table (tech_name text, work_date date, estimated_hours numeric, logged_hours numeric, logs integer)
language sql stable security definer
set search_path = ''
as $$
  select a.tech_name, a.work_date,
         round(coalesce(sum(a.allocated_estimated_hours), 0), 4),
         round(coalesce(sum(a.hours), 0), 4),
         count(*)::integer
  from coo.v_work_log_allocation a
  where a.check_in >= p_from and a.check_in < p_to
  group by a.tech_name, a.work_date
$$;

revoke all on function public.coo_brm_estimated_hours(timestamptz, timestamptz) from public, anon, authenticated;
grant execute on function public.coo_brm_estimated_hours(timestamptz, timestamptz) to service_role;
comment on function public.coo_brm_estimated_hours(timestamptz, timestamptz) is
  'For coo_dash (service role only): allocated estimated billable hours and logged hours per BRM tech per work date, for work logs checked in from p_from (inclusive) to p_to (exclusive). Feeds brm_utilization_pct (daily and weekly).';
