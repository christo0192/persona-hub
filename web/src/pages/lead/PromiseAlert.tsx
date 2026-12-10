/**
 * The open promises, under the pinned key facts on every tab: how many, then the three most urgent
 * (overdue first, then by due date), each in full with its state, what was promised, who promised
 * it and on which call. More than three: "and N more in Prepare" as part of the link, so the bar
 * never grows past three. Hidden when nothing is open.
 */
import type { OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { fmt, pl } from "../../lib/format";
import { isOpenPromise, promiseView, sortPromises } from "./logic";
import { StateWord } from "./parts/StateWord";
import { TAGGED_STATES } from "./tabsLogic";

/** How many open promises the bar shows in full. */
export const ALERT_MAX = 3;

export function PromiseAlert({ data, onOpen }: { data: OpenLead; onOpen: () => void }) {
  const open = sortPromises(data.promises).filter(isOpenPromise);
  if (!open.length) return null;
  const shown = open.slice(0, ALERT_MAX);
  const more = open.length - shown.length;
  const worst = promiseView(open[0]!, data.today).tone;
  return (
    <div className={`pa pa-${worst === "bad" ? "bad" : "warn"}`} data-testid="promise-alert">
      <p className="pa-h">
        <Icon name="flag" size={16} />
        <b>
          {fmt(open.length)} open {pl(open.length, "promise")}
        </b>
      </p>
      <div className="pa-r">
      <ul className="pa-l">
        {shown.map((p) => {
          const v = promiseView(p, data.today);
          return (
            <li key={p.promise_key} className="pa-i" data-testid="alert-promise">
              <StateWord label={v.label} tone={v.tone} tagged={TAGGED_STATES.has(v.label)} />
              <b className="pa-w">{p.what}</b>
              <span className="pa-m">
                {p.made_by === "lead" ? "The lead" : "The advisor"}
                {p.call_no != null ? ` · Call ${p.call_no}` : ""}
              </span>
            </li>
          );
        })}
      </ul>
      <button type="button" className="lk pa-go" onClick={onOpen} data-testid="open-in-prepare">
        {more > 0 ? `and ${fmt(more)} more in Prepare` : "Open in Prepare"}
        <Icon name="arrowR" size={16} />
      </button>
      </div>
    </div>
  );
}
