/**
 * Calls: every dialled call, newest first. Each stored call is one row: on the left its number,
 * day, time, length, PA, whether it connected and its analysis; on the right its summary and
 * everything said on it (by minute). Dials in a row that did not connect sit between them as one
 * thin row. 20 rows first, then Show all; the filter narrows to the calls with talk time. Without
 * every dial (still loading, switched off, an older server) the stored calls are listed instead.
 */
import { Link } from "react-router-dom";
import type { OpenLead } from "../../../api/types";
import { fmt, pl, shortDayOf, timeIst } from "../../../lib/format";
import { callHref } from "../../calls/callState";
import { callsNote, CALL_LIST_LIMIT, type DialFilter, dialsNote, dialsComplete, duration, NOT_MARKED_CONNECTED_NOTE } from "../logic";
import { Section } from "../parts/Section";
import { ItemTags, StateWord } from "../parts/StateWord";
import { Topic } from "../parts/Topic";
import { callGroups, ON_CALL_WORD, unlistedNote, type AttemptGroup, type CallRow, type ObjectionRow, type OnCallLine } from "../tabsLogic";

export function CallsTab({
  data,
  objections,
  evidence,
  filter,
  expanded,
  onFilter,
  onExpanded,
}: {
  data: OpenLead;
  objections: ObjectionRow[];
  evidence: Set<string>;
  filter: DialFilter;
  expanded: boolean;
  onFilter: (f: DialFilter) => void;
  onExpanded: (e: boolean) => void;
}) {
  const v = callGroups(data, filter, expanded, objections, evidence);
  const { lead } = data;
  const note = dialsComplete(data.dials) ? dialsNote(lead.calls, lead.connected_calls, data.dials.listed, data.dials.kept_from) : lead.calls > 0 ? callsNote(lead.calls, lead.connected_calls) : null;
  const choose = (f: DialFilter) => {
    onFilter(f);
    onExpanded(false);
  };
  const filterButtons = v.filter ? (
    <div className="acts dl-f" role="group" aria-label="Which calls to list" data-testid="dials-filter">
      <button type="button" className="btn btn-sm" aria-pressed={filter === "all"} onClick={() => choose("all")} data-testid="dials-filter-all">
        {v.filter.all}
      </button>
      <button type="button" className="btn btn-sm" aria-pressed={filter === "talk"} onClick={() => choose("talk")} data-testid="dials-filter-talk">
        {v.filter.talk}
      </button>
    </div>
  ) : null;
  const empty = v.complete ? (lead.calls > 0 ? "No dialled call is listed yet" : "No call yet") : lead.calls > 0 ? "No call has connected yet" : "No call yet";

  return (
    <div className="lp" data-testid="tab-calls">
      <Section
        title={v.complete ? "Calls dialled" : "Calls that connected"}
        count={v.listed + v.unlisted.length}
        right={filterButtons}
        sub={
          v.groups.length
            ? v.complete
              ? "Newest first. Each call with its summary and everything said on it; dials that did not connect sit between them."
              : "Newest first. Each call with its summary and everything said on it."
            : null
        }
        flush
        testId="lead-calls"
      >
        {v.groups.length ? (
          <div className="crs" id="lead-dials">
            {v.groups.map((g) => (g.kind === "call" ? <CallBlock key={g.key} row={g} /> : <Attempts key={g.key} group={g} />))}
          </div>
        ) : (
          <p className="muted lx-pad">{empty}</p>
        )}
        {v.unlisted.length ? (
          <div className="crs crs-un" data-testid="calls-unlisted">
            <p className="crs-h">Calls stored for this lead that the dial list leaves out</p>
            {v.unlisted.map((r) => (
              <CallBlock key={r.key} row={r} testId="unlisted-call" />
            ))}
          </div>
        ) : null}
        {v.orphan.length ? <Orphans lines={v.orphan} /> : null}
        {v.more || v.latestNote || v.notMarkedShown || note || v.unlisted.length || (!v.complete && data.calls.length >= CALL_LIST_LIMIT) ? (
          <div className="lx-foot lx-notes">
            {v.more ? (
              <button type="button" className="btn btn-sm" aria-expanded={expanded} aria-controls="lead-dials" onClick={() => onExpanded(!expanded)} data-testid="dials-more">
                {v.more}
              </button>
            ) : null}
            <div className="notes">
              {v.latestNote ? <p className="cs">{v.latestNote}</p> : null}
              {!v.complete && data.calls.length >= CALL_LIST_LIMIT ? <p className="cs">The latest {fmt(CALL_LIST_LIMIT)} are shown.</p> : null}
              {v.notMarkedShown ? (
                <p className="cs" data-testid="nmc-note">
                  {NOT_MARKED_CONNECTED_NOTE}
                </p>
              ) : null}
              {unlistedNote(v.unlisted.length) ? (
                <p className="cs" data-testid="unlisted-note">
                  {unlistedNote(v.unlisted.length)}
                </p>
              ) : null}
              {note ? (
                <p className="cs" data-testid="calls-note">
                  {note}
                </p>
              ) : null}
            </div>
          </div>
        ) : null}
      </Section>
    </div>
  );
}

function CallBlock({ row, testId = "dial-row" }: { row: CallRow; testId?: string }) {
  const tone = row.connected ? "ok" : "neu";
  return (
    <article className={`cr s-${tone}`} data-testid={testId} data-kind="call" aria-label={row.callNo != null ? `Call ${row.callNo}` : "Call"}>
      <div className="cm">
        <span className="cm-no">
          {row.callId && row.callNo != null ? (
            <Link className="lk" to={callHref(row.callId)}>
              {row.words.main}
            </Link>
          ) : (
            row.words.main
          )}
        </span>
        <span className="cm-d">
          {shortDayOf(row.startedAt)}, {timeIst(row.startedAt)}
        </span>
        <span className="cm-x">{[duration(row.durationMs), row.paName ? `PA ${row.paName}` : "PA not known"].filter(Boolean).join(" · ")}</span>
        <StateWord label={row.connected ? "Connected" : "Not marked connected"} tone={row.connected ? "ok" : "neu"} />
        {row.analysis ? <StateWord label={row.analysis.label} tone={row.analysis.tone} /> : <StateWord label="Nothing to analyse" tone="neu" />}
      </div>
      <div className="cb-body">
        {row.summary ? <p className="csum">{row.summary}</p> : <p className="csum muted">No summary for this call yet</p>}
        {row.lines.length ? (
          <>
            <h3 className="h4">
              On this call
              <span className="cnt">{row.lines.length}</span>
            </h3>
            <Lines lines={row.lines} />
          </>
        ) : null}
      </div>
    </article>
  );
}

function Lines({ lines }: { lines: OnCallLine[] }) {
  return (
    <ul className="ci">
      {lines.map((l) => (
        <li key={l.key} data-testid="on-call">
          <span className={`k k-${l.kind}`}>
            <i aria-hidden="true" />
            {ON_CALL_WORD[l.kind]}
          </span>
          <span className="ci-t">
            <Topic code={l.topic} text={l.text} />
            {l.note ? <span className="ci-n">{l.note}</span> : null}
          </span>
          <span className="ci-m">{l.minute != null ? `min ${l.minute}` : ""}</span>
          <span className="ci-s">
            {l.state ? <StateWord label={l.state.label} tone={l.state.tone} tagged={l.state.tagged} /> : null}
            <ItemTags main={l.main} provisional={l.provisional} evidence={l.evidence} />
          </span>
        </li>
      ))}
    </ul>
  );
}

function Attempts({ group }: { group: AttemptGroup }) {
  const n = group.rows.length;
  const pas = [...group.paNames, ...(group.paUnknown ? ["PA not known"] : [])];
  return (
    <div className="att" data-testid="dial-group">
      <span className="att-h">
        <StateWord label="Not connected" tone="neu" />
        <span className="muted">
          {fmt(n)} {pl(n, "dial")}
        </span>
      </span>
      <ul className="att-l">
        {group.rows.map((r) => (
          <li key={r.key} data-testid="dial-row" data-kind="attempt">
            <b>{r.when}</b>
            {r.length ? ` (${r.length})` : ""}
          </li>
        ))}
        <li className="att-pa">{pas.map((p) => (p === "PA not known" ? p : `PA ${p}`)).join(", ")}</li>
        <li className="att-pa">Nothing to analyse</li>
      </ul>
    </div>
  );
}

function Orphans({ lines }: { lines: OnCallLine[] }) {
  return (
    <div className="cr cr-orph" data-testid="calls-orphan">
      <div className="cm">
        <span className="cm-no">Not tied to a listed call</span>
        <span className="cm-x">Older than the calls kept, or with no call</span>
      </div>
      <div className="cb-body">
        <Lines lines={lines} />
      </div>
    </div>
  );
}
