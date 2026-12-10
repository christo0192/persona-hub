/**
 * Where something was said: "Call 4 · 7 Dec · min 12.4" as three aligned columns, so the call, the
 * date and the minute line up down a table or a list. With `to` it links to the call; its name is
 * the same words in a sentence ("Call 4, 7 Dec, minute 12.4").
 */
import { Link } from "react-router-dom";
import { shortDayOf } from "../../../lib/format";

export function callRefWords(callNo: number | null, date: string | null, minute: number | null): string {
  const parts = [callNo != null ? `Call ${callNo}` : "On a call"];
  if (date) parts.push(shortDayOf(date));
  if (minute != null) parts.push(`minute ${minute}`);
  return parts.join(", ");
}

export function CallRef({
  callNo,
  date,
  minute,
  to,
  noCall = "No call",
}: {
  callNo: number | null;
  /** a timestamp (shown as its IST day) */
  date: string | null;
  minute?: number | null;
  /** the call's address, when it is one of the lead's stored calls */
  to?: string | null;
  /** the words when there is no call */
  noCall?: string;
}) {
  const inner = (
    <>
      <b>{callNo != null ? `Call ${callNo}` : noCall}</b>
      <span>{date ? shortDayOf(date) : ""}</span>
      <span>{minute != null ? `min ${minute}` : ""}</span>
    </>
  );
  if (to && callNo != null) {
    return (
      <Link className="cref cref-l" to={to} aria-label={callRefWords(callNo, date, minute ?? null)}>
        {inner}
      </Link>
    );
  }
  return <span className="cref">{inner}</span>;
}
