import { useRef, type CSSProperties, type KeyboardEvent } from "react";
import { LOOKS, useLook, type Look } from "./look";

/** "Look: Dark | Bold", a radio group in the prototype's segmented style. */
export function LookControl() {
  const [look, setLook] = useLook();
  const group = useRef<HTMLDivElement>(null);
  const index = Math.max(0, LOOKS.findIndex((l) => l.id === look));

  const choose = (l: Look, focus = false) => {
    setLook(l);
    if (focus) requestAnimationFrame(() => group.current?.querySelector<HTMLElement>(`[data-v="${l}"]`)?.focus());
  };

  const onKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    let step = 0;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") step = 1;
    else if (e.key === "ArrowLeft" || e.key === "ArrowUp") step = -1;
    if (!step) return;
    e.preventDefault();
    const next = LOOKS[(index + step + LOOKS.length) % LOOKS.length];
    if (next) choose(next.id, true);
  };

  return (
    <div className="ctl" id="ctl-look">
      <span className="ctl-l" id="look-l">
        Look
      </span>
      <div
        className="seg"
        id="look"
        role="radiogroup"
        aria-labelledby="look-l"
        ref={group}
        style={{ "--n": LOOKS.length, "--k": index } as CSSProperties}
      >
        <span className="seg-i" aria-hidden="true" />
        {LOOKS.map((l) => (
          <button
            key={l.id}
            type="button"
            role="radio"
            data-v={l.id}
            aria-checked={l.id === look}
            tabIndex={l.id === look ? 0 : -1}
            onClick={() => choose(l.id)}
            onKeyDown={onKey}
          >
            {l.label}
          </button>
        ))}
      </div>
    </div>
  );
}
