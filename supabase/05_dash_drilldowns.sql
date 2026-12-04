-- 05_dash_drilldowns.sql
-- Applied 2026-12-04 as two Supabase migrations (project bpm-etl): coo_dash_drilldown_views,
-- then coo_dash_past_due_bucket_wrapper. Kept as a record of exactly what ran; safe to re-run
-- (grant / create or replace / revoke).
--
-- The COO Dash Softr block's two drill-down lists now read Supabase instead of the Airtable
-- Tasks and Touchpoint Tracker tables, which stop updating on Dec 5: the Past-Due Tasks
-- breakdown by responsible party (coo.v_dash_past_due_tasks) and the touchpoint links behind
-- the Touchpoint Tracker cards (coo.v_dash_touchpoints). Softr reads them through the
-- softr_reader connection ("BPM DOS (Supabase scorecard (read-only)) #2").
-- The second migration fixes a permission error: softr_reader can't use work.due_bucket()
-- directly, so the view calls a security-definer wrapper, coo.task_due_bucket().
-- Checked in a Softr preview on Dec 4: 62 past-due tasks (Personal tasks left out, as before)
-- by responsible party with My Team's Work links, and touchpoint links resolve to their records.

-- ---- Migration coo_dash_drilldown_views -------------------------------------------------

-- COO Dash drill-down lists from Supabase. The Airtable copies of Ops Hub Tasks and Touchpoint
-- Tracker stop updating on Dec 5, so the COO Dash Softr block reads these two views instead,
-- through the softr_reader connection. Staff names, task status and type, touchpoint summary
-- and parties only.
grant usage on schema coo to softr_reader;

-- Past-due tasks, same rule as coo.v_live past_due_tasks (and the Airtable Task Due formula).
create or replace view coo.v_dash_past_due_tasks as
select t.id,
       'Past Due'::text as task_due,
       t.status,
       t.task_type,
       t.responsible_party_id,
       s.staff_member as responsible_party
from work.tasks t
left join people.staff s on s.id = t.responsible_party_id
where work.due_bucket(t.status, t.waiting_on, t.target_date) = 'Past Due'
  and coalesce(t.status, '') not in ('Complete', 'N/A', 'Project Cancelled');

comment on view coo.v_dash_past_due_tasks is
  'COO Dash Past-Due Tasks drill-down (by responsible party). Same rule as coo.v_live past_due_tasks. Source: Atlas work.tasks, people.staff. Read by Softr (softr_reader).';

-- Touchpoints, so the COO Dash can link a metric detail line to its touchpoint record.
create or replace view coo.v_dash_touchpoints as
select x.id, x.summary, x.involved_parties, x.status, x.incident_date
from work.touchpoint_tracker_live x
order by x.incident_date desc nulls last, x.id;

comment on view coo.v_dash_touchpoints is
  'COO Dash touchpoint links: summary and involved parties of each touchpoint, newest first. Source: Atlas work.touchpoint_tracker_live. Read by Softr (softr_reader).';

grant select on coo.v_dash_past_due_tasks, coo.v_dash_touchpoints to softr_reader;

-- ---- Migration coo_dash_past_due_bucket_wrapper -----------------------------------------

-- softr_reader can't call work.due_bucket() through the view (it calls work.today_et(), and
-- softr_reader has no access to the work schema). A security-definer wrapper owned by postgres
-- keeps Jeremy's due_bucket rule as the single source of truth.
create or replace function coo.task_due_bucket(p_status text, p_waiting text, p_due date)
returns text
language sql stable security definer
set search_path = ''
as $$ select work.due_bucket(p_status, p_waiting, p_due) $$;

revoke all on function coo.task_due_bucket(text, text, date) from public, anon, authenticated;
grant execute on function coo.task_due_bucket(text, text, date) to softr_reader;
comment on function coo.task_due_bucket(text, text, date) is
  'Atlas work.due_bucket() for readers without access to the work schema (softr_reader, through coo.v_dash_past_due_tasks).';

create or replace view coo.v_dash_past_due_tasks as
select t.id,
       'Past Due'::text as task_due,
       t.status,
       t.task_type,
       t.responsible_party_id,
       s.staff_member as responsible_party
from work.tasks t
left join people.staff s on s.id = t.responsible_party_id
where coo.task_due_bucket(t.status, t.waiting_on, t.target_date) = 'Past Due'
  and coalesce(t.status, '') not in ('Complete', 'N/A', 'Project Cancelled');
