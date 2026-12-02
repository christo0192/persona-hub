/**
 * The top-bar search: Enter opens /search?q=... (api.search_leads matches a lead id or words from
 * the analysed calls). "/" focuses it from anywhere.
 */
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { Icon } from "../components/Icon";

export const SEARCH_MIN = 2;
export const SEARCH_MAX = 100;

export function SearchBox() {
  const navigate = useNavigate();
  const location = useLocation();
  const input = useRef<HTMLInputElement>(null);
  const [value, setValue] = useState("");

  useEffect(() => {
    if (location.pathname === "/search") setValue(new URLSearchParams(location.search).get("q") ?? "");
  }, [location.pathname, location.search]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
      const tag = (document.activeElement?.tagName ?? "").toUpperCase();
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
      e.preventDefault();
      input.current?.focus();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const q = value.trim();
    if (q.length < SEARCH_MIN) return;
    navigate(`/search?q=${encodeURIComponent(q.slice(0, SEARCH_MAX))}`);
  };

  return (
    <form className="find" role="search" onSubmit={submit}>
      <Icon name="search" size={16} />
      <label className="vh" htmlFor="find">
        Search lead ID or words from calls
      </label>
      <input
        id="find"
        ref={input}
        type="search"
        value={value}
        maxLength={SEARCH_MAX}
        autoComplete="off"
        spellCheck={false}
        placeholder="Lead ID or words from calls"
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            setValue("");
            input.current?.blur();
          }
        }}
      />
      <kbd className="kbd" aria-hidden="true">
        /
      </kbd>
    </form>
  );
}
