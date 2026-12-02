/** The two approved looks. The choice is remembered in this browser (public/look.js applies it before paint). */
import { useCallback, useState } from "react";

export type Look = "dark" | "bold";
export const LOOKS: { id: Look; label: string }[] = [
  { id: "dark", label: "Dark" },
  { id: "bold", label: "Bold" },
];
export const LOOK_KEY = "persona-hub:look";

export function readLook(): Look {
  try {
    const v = window.localStorage.getItem(LOOK_KEY);
    if (v === "dark" || v === "bold") return v;
  } catch {
    /* storage blocked */
  }
  const attr = document.documentElement.getAttribute("data-finish");
  return attr === "bold" ? "bold" : "dark";
}

export function applyLook(look: Look): void {
  document.documentElement.setAttribute("data-finish", look);
  try {
    window.localStorage.setItem(LOOK_KEY, look);
  } catch {
    /* storage blocked: the look lasts for this page only */
  }
}

export function useLook(): [Look, (l: Look) => void] {
  const [look, setLook] = useState<Look>(() => readLook());
  const set = useCallback((l: Look) => {
    applyLook(l);
    setLook(l);
  }, []);
  return [look, set];
}
