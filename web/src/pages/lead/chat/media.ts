/** Media queries for the chat panel, read live: a change of the setting re-renders the reader. */
import { useSyncExternalStore } from "react";

function list(query: string): MediaQueryList | null {
  return typeof window !== "undefined" && typeof window.matchMedia === "function" ? window.matchMedia(query) : null;
}

/** True while the media query matches (false where matchMedia is missing). */
export function mediaMatches(query: string): boolean {
  return !!list(query)?.matches;
}

/** The media query's current answer, updated when it changes. */
export function useMedia(query: string): boolean {
  return useSyncExternalStore(
    (onChange) => {
      const m = list(query);
      if (!m || typeof m.addEventListener !== "function") return () => undefined;
      m.addEventListener("change", onChange);
      return () => m.removeEventListener("change", onChange);
    },
    () => mediaMatches(query),
    () => false,
  );
}

export const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";
export const NO_HOVER = "(hover: none)";
/** The width at which the popover becomes a full-screen sheet (chat.css uses the same). */
export const PHONE = "(max-width: 639px)";
