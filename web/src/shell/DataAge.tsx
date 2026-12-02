import { useFreshness } from "../api/queries";
import { freshnessLine } from "./freshness";

/** The data-age line in the top bar (design 4.8). */
export function DataAge() {
  const q = useFreshness();
  const line = freshnessLine(q.data, q.isError);
  return (
    <p className={`stamp lvl-${line.level}`} data-testid="freshness" aria-live="polite">
      <i className="live" aria-hidden="true" />
      <span className="stamp-t">
        <span>{line.facts}</span>
        {line.analysis ? <span>{line.analysis}</span> : null}
        {line.warning ? <b>{line.warning}</b> : null}
      </span>
    </p>
  );
}
