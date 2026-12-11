-- private.lead_insight: the searchable text of a card is no longer stored. The GIN index is built
-- on the expression the stored column held, and search reads that expression.
--
-- APPLY AT NIGHT WITH THE WORKER STOPPED. The migration holds ACCESS EXCLUSIVE on
-- private.lead_insight from its drop index (the second statement) until it commits, including the whole
-- index build, which reads every card once (tens of seconds on a large table). Reads of
-- lead_insight (search, lead pages, lists) wait until it commits, as writes do. migrate.py's
-- statement_timeout (300 s for the whole file) and lock_timeout (10 s) are enough; like every
-- earlier index-building migration this is a plain create index inside the migration's
-- transaction (concurrently cannot run in a transaction).
--
-- Before: search_tsv tsvector generated always as
--   (jsonb_to_tsvector('simple'::regconfig, card - 'story', '["string"]'::jsonb)) stored
-- (20261203000700), with the GIN index lead_insight_search_tsv_idx on it. The stored column is a
-- second copy of every card's text, larger than the cards themselves, and every analysis wrote it
-- again with the card and its history copy.
--
-- Now:
--   * the column and its index are dropped; worker.lead_insight (a select * view, so it named the
--     column) is dropped first and recreated afterwards with the grants of 20261203000700
--     (nothing for public, anon, authenticated or service_role; select, insert, update and delete
--     for hub_worker);
--   * lead_insight_search_idx: a GIN index on
--       jsonb_to_tsvector('simple'::regconfig, card - 'story', '["string"]'::jsonb)
--     the column's own expression (immutable, as the generated column required), with built-in
--     functions only. It is written out in full here and in the three places that search with it
--     (the planner uses an expression index only for the same expression). It is deliberately not
--     wrapped in a function of schema private: an index expression's functions are checked for
--     EXECUTE as the user who writes the row, and hub_worker (which writes cards through
--     worker.lead_insight) may execute no private function;
--   * private.lead_text_hits: lt.search_tsv @@ p_tsq becomes the expression on lt.card @@ p_tsq;
--   * api.search_leads: the two exact tests of a loosened phrase (x.search_tsv @@ v_tsq) become
--     the expression on x.card @@ v_tsq. That test now builds the vector from the card for each
--     candidate it reads (at most 51 a page, one primary-key probe each, as before).
--   Every other character of both functions is the text of 20261217002400_search_common_words;
--   create or replace keeps their owner, settings and grants.
--
-- Why the results cannot change: every searched vector is the same function of the same card as
-- the stored one was (db/tests/test_search_text_index.py compares them row by row), and the index
-- answers the same queries the old one answered, so the same leads, order, snippets and cursors.
--
-- The bytes of the dropped column are returned only when the table is rewritten
-- (tools/deploy/reclaim.py, run by hand at night).

set role hub_api;

drop view worker.lead_insight;
drop index private.lead_insight_search_tsv_idx;
alter table private.lead_insight drop column search_tsv;
create index lead_insight_search_idx on private.lead_insight
  using gin (jsonb_to_tsvector('simple'::regconfig, card - 'story', '["string"]'::jsonb));
create view worker.lead_insight as select * from private.lead_insight;
revoke all on worker.lead_insight from public, anon, authenticated, service_role;
grant select, insert, update, delete on worker.lead_insight to hub_worker;

-- ---------------------------------------------------------------------------
-- private.lead_text_hits: the leads whose analysed text matches, through the GIN index only
-- ---------------------------------------------------------------------------
create or replace function private.lead_text_hits(p_tsq tsquery, p_after text)
returns setof text
language sql
stable
set search_path = ''
set enable_seqscan = off
set enable_indexscan = off
set enable_indexonlyscan = off
-- a hit bitmap takes about 64 bytes per heap page with hits; 64MB keeps it exact (never lossy, which
-- would recheck vectors for plain words) up to about a million pages, far beyond this table
set work_mem = '64MB'
as $$
  select lt.lead_id
    from private.lead_insight lt
   where jsonb_to_tsvector('simple'::regconfig, lt.card - 'story', '["string"]'::jsonb) @@ p_tsq
     and lt.lead_id || '' > p_after
   order by lt.lead_id
$$;

-- ---------------------------------------------------------------------------
-- api.search_leads: lead id (partial) or words in the analysed quotes and summaries
-- ---------------------------------------------------------------------------
create or replace function api.search_leads(p_q text, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_q      text;
  v_esc    text;
  v_like   text;
  v_prefix text;
  v_tsq    tsquery;
  v_text   boolean;
  v_wide   boolean;
  v_cursor jsonb;
  v_ck     numeric;
  v_cid    text;
  v_after  text;
  v_loose  tsquery;
  v_recheck boolean;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'search');

  v_q := btrim(p_q);
  if v_q is null or length(v_q) < 2 or length(v_q) > 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'q must be 2 to 100 characters';
  end if;

  v_cursor := private.decode_cursor(p_cursor, 'search');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'k') is distinct from 'number' or jsonb_typeof(v_cursor -> 'id') is distinct from 'string'
       or (v_cursor ->> 'id') !~ '^[A-Za-z0-9_-]{1,64}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_ck := (v_cursor ->> 'k')::numeric;
    v_cid := v_cursor ->> 'id';
  end if;
  -- the text branches' lower bound on lead_id: the cursor's id when the cursor is on a text hit,
  -- else '' (below every lead id, which is never empty); see the note at the top
  v_after := case when v_cursor is not null and v_ck = 2 then v_cid else '' end;

  v_esc := replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_');
  v_like := '%' || v_esc || '%';
  v_prefix := v_esc || '%';
  v_tsq := websearch_to_tsquery('simple'::regconfig, v_q);
  -- the text is searched only for a query with a positive term (see 20261215002250_search_speed)
  v_text := numnode(v_tsq) > 0 and querytree(v_tsq) <> 'T';
  -- the query the GIN index is given: for a query with a phrase a looser one that needs no recheck
  -- of the stored vectors, and then the exact query is tested on the candidates a page can reach
  -- (v_recheck); otherwise the exact query itself (see the note at the top)
  v_loose := private.search_loose_query(v_tsq);
  v_recheck := v_loose is not null;
  v_loose := coalesce(v_loose, v_tsq);
  -- the roles private.in_scope lets see every lead: keep this list in step with in_scope
  v_wide := coalesce(v.app_role in ('leadership', 'admin'), false);

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
    count(*) filter (where x.rn <= 50),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
    coalesce(bool_or(x.rn > 50), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by h.match_rank, h.lead_id) as rn,
      jsonb_build_object('kind', 'search', 'k', h.match_rank, 'id', h.lead_id) as k,
      jsonb_build_object(
        'lead_id', h.lead_id,
        'persona_code', lp.persona_code,
        'lead_status', h.lead_status,
        'status_bucket', h.status_bucket,
        'owner_name', o.name,
        'matched', case when h.match_rank < 2 then 'lead_id' else 'text' end,
        'snippet', left(coalesce(
          (select ts_headline('simple'::regconfig, i.quote, v_tsq,
                              'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
           from private.lead_item i
           where i.lead_id = h.lead_id and i.quote is not null
             and to_tsvector('simple'::regconfig, i.quote) @@ v_tsq
           order by i.call_started_at nulls last, i.item_id
           limit 1),
          case when h.match_rank = 2 and li.card ->> 'summary' is not null
               then ts_headline('simple'::regconfig, li.card ->> 'summary', v_tsq,
                                'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
          end), 300)) as j
    from (
      select m.*
      from (
        -- wide scope (leadership, admin), lead ids, through the trigram index lead_lead_id_trgm_idx:
        -- rank 0 when the id starts with q, else 1; not run once the cursor is past rank 1
        (select d.lead_id, d.lead_status, d.status_bucket, d.owner_person_id, d.match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
                  case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
           from private.lead l
           where v_wide and (v_cursor is null or v_ck <= 1)
             and l.lead_id ilike v_like
             and private.in_scope(l, v)
         ) as d
         where v_cursor is null or (d.match_rank, d.lead_id) > (v_ck, v_cid)
         order by d.match_rank, d.lead_id
         limit 51)
        union all
        -- wide scope, words in the analysed text, rank 2: the candidates after the cursor in id order
        -- (private.lead_text_hits, the GIN index only), joined to their lead, without the leads whose
        -- id matches (they are in the branch above with their better rank, so each appears once), in
        -- scope, cut at 51. The candidates come out of the function scan already in order (with
        -- ordinality), so the join is a nested loop that stops with the 51st row; the exact test of
        -- a loosened query is written on the candidate (t.lead_id), so it is a filter on that ordered
        -- scan and runs only on the candidates read before the cut, one primary-key probe each
        (select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id, 2::numeric as match_rank
         from private.lead_text_hits(v_loose, v_after) with ordinality as t (lead_id, n)
         join private.lead l on l.lead_id = t.lead_id
         where v_wide and v_text and (v_cursor is null or v_ck <= 2)
           and l.lead_id not ilike v_like
           and private.in_scope(l, v)
           and case when v_recheck
                    then coalesce((select jsonb_to_tsvector('simple'::regconfig, x.card - 'story', '["string"]'::jsonb) @@ v_tsq from private.lead_insight x
                                   where x.lead_id = t.lead_id), false)
                    else true end
         order by t.n
         limit 51)
        union all
        -- narrow scope (advisor, manager), lead ids of the caller's own leads, found through the
        -- owner and manager indexes (the owner / manager condition only repeats what in_scope
        -- requires of them); the insight table is not read
        (select d.lead_id, d.lead_status, d.status_bucket, d.owner_person_id, d.match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
                  case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
           from private.lead l
           where not v_wide and (v_cursor is null or v_ck <= 1)
             and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
             and private.in_scope(l, v)
             and l.lead_id ilike v_like
         ) as d
         where v_cursor is null or (d.match_rank, d.lead_id) > (v_ck, v_cid)
         order by d.match_rank, d.lead_id
         limit 51)
        union all
        -- narrow scope, words in the analysed text, rank 2: the caller's own leads whose id does not
        -- match and that are among the candidates after the cursor (private.lead_text_hits, the GIN
        -- index only; no vector is tested lead by lead), in id order; the exact test of a loosened
        -- phrase runs above that subquery (offset 0: a condition is not moved into a subquery with
        -- an offset, so the test stays above the sort), on these candidates in
        -- order, and stops with the 51st hit. The subquery itself is not cut: it holds at most the
        -- caller's own leads, read without any vector, and a cut in id order would let a generic plan
        -- (which cannot know the scope's size) walk the whole lead table in id order to stop early
        (select c.lead_id, c.lead_status, c.status_bucket, c.owner_person_id, 2::numeric as match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id
           from private.lead l
           where not v_wide and v_text and (v_cursor is null or v_ck <= 2)
             and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
             and private.in_scope(l, v)
             and l.lead_id not ilike v_like
             and l.lead_id in (select t.lead_id from private.lead_text_hits(v_loose, v_after) as t (lead_id))
           order by l.lead_id
           offset 0
         ) as c
         where case when v_recheck
                    then coalesce((select jsonb_to_tsvector('simple'::regconfig, x.card - 'story', '["string"]'::jsonb) @@ v_tsq from private.lead_insight x
                                   where x.lead_id = c.lead_id), false)
                    else true end
         order by c.lead_id
         limit 51)
      ) as m
      where v_cursor is null or (m.match_rank, m.lead_id) > (v_ck, v_cid)
      order by m.match_rank, m.lead_id
      limit 51
    ) as h
    left join private.lead_persona lp on lp.lead_id = h.lead_id
    left join private.lead_insight li on li.lead_id = h.lead_id
    left join private.person o on o.person_id = h.owner_person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'search', null,
    jsonb_build_object('q', v_q, 'page', p_cursor is not null), v_count);

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

reset role;
