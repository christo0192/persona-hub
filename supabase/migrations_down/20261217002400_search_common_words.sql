-- Down for 20261217002400_search_common_words.sql: puts back the text of api.search_leads from
-- 20261215002250_search_speed.sql, unchanged (the branches of the hit query unbounded, cut to 51
-- rows only after their union), then drops private.lead_text_hits and
-- private.search_loose_query, which only that text used.
-- create or replace keeps the function's owner and grants. No table or index changes.

set role hub_api;

-- api.search_leads as in 20261215002250_search_speed.sql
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

  v_esc := replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_');
  v_like := '%' || v_esc || '%';
  v_prefix := v_esc || '%';
  v_tsq := websearch_to_tsquery('simple'::regconfig, v_q);
  -- the text is searched only for a query with a positive term (see the note at the top)
  v_text := numnode(v_tsq) > 0 and querytree(v_tsq) <> 'T';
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
        -- wide scope (leadership, admin): two indexed branches
        select (u.lead_row).lead_id, (u.lead_row).lead_status, (u.lead_row).status_bucket,
               (u.lead_row).owner_person_id, u.match_rank
        from (
          -- lead ids, through the trigram index lead_lead_id_trgm_idx
          select l as lead_row, case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
          from private.lead l
          where v_wide and l.lead_id ilike v_like
          union all
          -- words in the analysed text, through the GIN index lead_insight_search_tsv_idx, joined to
          -- the lead by primary key; a lead whose id matches too is in the branch above with its
          -- better rank, so it is left out here and appears once
          select l as lead_row, 2::numeric as match_rank
          from private.lead_insight lt
          join private.lead l on l.lead_id = lt.lead_id
          where v_wide and v_text and lt.search_tsv @@ v_tsq
            and l.lead_id not ilike v_like
        ) as u
        where private.in_scope(u.lead_row, v)
        union all
        -- narrow scope (advisor, manager), a query with a text part: the old condition on the
        -- caller's own leads, found through the owner and manager indexes (the owner / manager
        -- condition only repeats what in_scope requires of them); the id test comes first, so a
        -- lead that matches by id never needs its vector
        select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
               case when l.lead_id ilike v_prefix then 0
                    when l.lead_id ilike v_like then 1
                    else 2 end::numeric as match_rank
        from private.lead l
        left join private.lead_insight lt on lt.lead_id = l.lead_id
        where not v_wide and v_text
          and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
          and private.in_scope(l, v)
          and (l.lead_id ilike v_like or lt.search_tsv @@ v_tsq)
        union all
        -- narrow scope, a query without a text part: lead ids only, the insight table is not read
        select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
               case when l.lead_id ilike v_prefix then 0
                    when l.lead_id ilike v_like then 1
                    else 2 end::numeric as match_rank
        from private.lead l
        where not v_wide and not v_text
          and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
          and private.in_scope(l, v)
          and l.lead_id ilike v_like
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

drop function private.lead_text_hits(tsquery, text);
drop function private.search_loose_query(tsquery);

reset role;
