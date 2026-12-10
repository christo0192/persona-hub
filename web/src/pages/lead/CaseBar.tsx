/**
 * The pinned bar under the top bar, on every tab: the lead's key facts (persona, stage, lead
 * status, owner, calls, last connected, follow-up), the open promises, then the tab list (passed
 * in, so the page keeps the tab state). It measures its own height into --lead-sticky-h on the
 * document root, so the page scrolls focused things and "Open in Prepare" clear of it.
 */
import { useEffect, useRef, type ReactNode } from "react";
import { usePersonaNames } from "../../api/queries";
import type { OpenLead } from "../../api/types";
import { GROUP_NAMES, PersonaChip, personaLabel, personaSlot } from "../../components/PersonaMark";
import { fmt, shortDay, shortDayOf } from "../../lib/format";
import { TODO_STATE } from "../../lib/labels";
import { cssRect } from "../../lib/uiScale";
import { useCurrentUser } from "../../shell/MeContext";
import { PromiseAlert } from "./PromiseAlert";
import { StateWord } from "./parts/StateWord";
import { ownerWords } from "./Summary";
import { TAGGED_STATES } from "./tabsLogic";

function Fact({ label, children, testId }: { label: string; children: ReactNode; testId?: string }) {
  return (
    <div className="cb-f" data-testid={testId}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

export function CaseBar({ data, onOpenPromises, children }: { data: OpenLead; onOpenPromises: () => void; children: ReactNode }) {
  const me = useCurrentUser();
  const { names } = usePersonaNames();
  const bar = useRef<HTMLDivElement>(null);
  const { lead, state, persona } = data;
  const todo = TODO_STATE[state.todo_state];
  const code = persona?.persona_code ?? null;
  const shown = code === "PROV" ? (persona?.persona_suggested ?? null) : code;

  useEffect(() => {
    const el = bar.current;
    const root = document.documentElement;
    if (!el) return;
    const write = () => root.style.setProperty("--lead-sticky-h", `${Math.ceil(cssRect(el).height)}px`);
    write();
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(write);
    ro?.observe(el);
    return () => {
      ro?.disconnect();
      root.style.removeProperty("--lead-sticky-h");
    };
  }, []);

  return (
    <div className="case" ref={bar} data-testid="case-bar">
      <div className="cb">
        <div className="cb-p" data-testid="lead-badges">
          {shown && personaSlot(shown) ? (
            <PersonaChip
              code={shown}
              name={personaLabel(shown, names)}
              href={`/personas/${shown}`}
              low={code === "PROV" ? "Provisional" : undefined}
            />
          ) : (
            <span className="cb-grp">{code ? (GROUP_NAMES[code] ?? code) : "Not analysed yet"}</span>
          )}
        </div>
        <dl className="cb-fs">
          <Fact label="Stage" testId="cb-stage">
            <StateWord label={todo.label} tone={todo.tone} tagged={TAGGED_STATES.has(todo.label)} />
          </Fact>
          <Fact label="Lead status">{lead.lead_status ?? <span className="muted">Not set</span>}</Fact>
          <Fact label="Owner">{ownerWords(lead, me.person_id)}</Fact>
          <Fact label="Calls" testId="cb-calls">
            {fmt(lead.calls)} dialled · {fmt(lead.connected_calls)} connected
          </Fact>
          <Fact label="Last connected">{lead.last_connected_at ? shortDayOf(lead.last_connected_at) : "None"}</Fact>
          {lead.followup_on ? (
            <Fact label="Follow-up on">{shortDay(lead.followup_on)}</Fact>
          ) : lead.recontact_on ? (
            <Fact label="Call again on">{shortDay(lead.recontact_on)}</Fact>
          ) : null}
        </dl>
      </div>
      <PromiseAlert data={data} onOpen={onOpenPromises} />
      <div className="cb-tabs">{children}</div>
    </div>
  );
}
