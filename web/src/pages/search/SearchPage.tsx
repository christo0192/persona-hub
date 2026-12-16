/**
 * Search (/search?q=): api.search_leads, 50 results a page with keyset "Load more". Matches a lead
 * id or words in the analysed quotes and summaries of the leads the caller can see; the top-bar
 * search box routes here. What matched is shown as the API returns it (the lead id, or a snippet
 * with the matched words highlighted). A query that is one lead id with no row of exactly that id
 * gets the offer to load the lead again (LoadLeadPanel), when loading is on for the person.
 */
import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../../api/functions";
import { useKeysetList } from "../../api/keyset";
import { usePersonaNames } from "../../api/queries";
import type { Me, SearchRow } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { Icon } from "../../components/Icon";
import { PageHeader } from "../../components/PageHeader";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { fmt, pl } from "../../lib/format";
import { offerFor } from "../../api/leadLoad";
import { useCurrentUser } from "../../shell/MeContext";
import { LoadLeadPanel } from "../lead/LoadLeadPanel";
import { LeadLink, PersonaCell, StatusCell, leadHref } from "../leads/cells";
import { SEARCH_MIN_CHARS, cleanQuery, snippetParts } from "./snippet";
import "../../styles/lists.css";

export function SearchPage() {
  const me = useCurrentUser();
  const [params] = useSearchParams();
  const q = cleanQuery(params.get("q"));
  const tooShort = q.length < SEARCH_MIN_CHARS;
  return (
    <div data-testid="search-page">
      <PageHeader title="Search" sub={tooShort ? "Lead ID or words from the calls" : `Results for "${q}"`} />
      {tooShort ? (
        <EmptyState
          page
          icon="search"
          title={q ? "Type at least 2 characters" : "Search for a lead"}
          body="Type a lead ID or words from the calls in the search box at the top, then press Enter. Press / to jump there."
        />
      ) : (
        <Results me={me} q={q} />
      )}
    </div>
  );
}

export { SearchPage as Component };

function Matched({ row }: { row: SearchRow }) {
  if (row.matched === "lead_id") return <span>Lead ID</span>;
  if (!row.snippet) return <span className="muted">Words from the calls</span>;
  return (
    <span className="snip">
      {snippetParts(row.snippet).map((p, i) =>
        p.hit ? (
          <mark className="hl" key={i}>
            {p.text}
          </mark>
        ) : (
          <span key={i}>{p.text}</span>
        ),
      )}
    </span>
  );
}

function Results({ me, q }: { me: Me; q: string }) {
  const { names } = usePersonaNames();
  const list = useKeysetList<SearchRow>(["search_leads", q], (cursor, signal) => api.search_leads({ p_q: q, p_cursor: cursor }, { signal }));

  const columns = useMemo<Column<SearchRow>[]>(() => {
    const cols: Column<SearchRow>[] = [
      { id: "lead", header: "Lead ID", cell: (r) => <LeadLink id={r.lead_id} /> },
      { id: "persona", header: "Persona", cell: (r) => <PersonaCell code={r.persona_code} names={names} /> },
      { id: "status", header: "Lead status", cell: (r) => <StatusCell status={r.lead_status} bucket={r.status_bucket} /> },
    ];
    if (me.role !== "pa") cols.push({ id: "pa", header: "PA", cell: (r) => r.owner_name ?? <span className="muted">Not matched</span> });
    cols.push({ id: "matched", header: "What matched", cell: (r) => <Matched row={r} /> });
    return cols;
  }, [me.role, names]);

  const waitingOnLimit = list.isPending && list.failureReason?.kind === "rate_limited";
  const offer = list.isSuccess && !list.hasNextPage ? offerFor(q, list.rows) : null;

  let body;
  if (waitingOnLimit) {
    body = (
      <div className="empty sm" role="status" data-testid="search-rate-limited">
        <span className="empty-i">
          <Icon name="info" size={20} />
        </span>
        <h2>Too many searches in the last hour</h2>
        <p>Persona Hub will try again by itself in a minute. You can leave this page open.</p>
      </div>
    );
  } else if (list.isPending) {
    body = <LoadingBlock rows={5} label="Searching" />;
  } else if (list.isError && !list.rows.length) {
    body = <ErrorBlock error={list.error} onRetry={() => void list.refetch()} title={list.error?.kind === "rate_limited" ? "Too many searches in the last hour" : undefined} />;
  } else if (!list.rows.length) {
    const empty = (
      <EmptyState
        icon="search"
        title={`No leads match "${q}"`}
        body="Search looks at lead IDs and at words in the analysed calls of the leads you can see. Try a shorter part of the ID or other words."
      />
    );
    body = offer ? <LoadLeadPanel key={offer} leadId={offer} title={`No leads match "${q}"`} fallback={empty} /> : empty;
  } else {
    body = (
      <>
        <DataTable
          caption={`Search results for ${q}`}
          columns={columns}
          rows={list.rows}
          getRowId={(r) => r.lead_id}
          rowHref={(r) => leadHref(r.lead_id)}
          testId="search-table"
          footer={{
            shown: list.rows.length,
            hasMore: !!list.hasNextPage,
            loadingMore: list.isFetchingNextPage,
            onLoadMore: () => void list.fetchNextPage(),
            noun: pl(list.rows.length, "result"),
          }}
        />
        {list.isError ? (
          <div className="card-f">
            <ErrorBlock error={list.error} onRetry={() => void list.refetch()} title="More results did not load" />
          </div>
        ) : null}
        {offer ? (
          <div className="card-f">
            <LoadLeadPanel key={offer} leadId={offer} title={`No lead with the ID ${offer}`} fallback={null} />
          </div>
        ) : null}
      </>
    );
  }

  const count = list.rows.length;
  return (
    <Card
      title={list.isSuccess ? (list.hasNextPage ? `First ${fmt(count)} results` : `${fmt(count)} ${pl(count, "result")}`) : "Results"}
      sub="Lead IDs first, then words from the analysed calls"
      flush
      testId="search-card"
    >
      {body}
    </Card>
  );
}
