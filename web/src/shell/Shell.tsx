/**
 * The app shell from the prototype: maintenance banner, sidebar (navigation and the profile
 * block), top bar (search, data age, Look), and the page.
 */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { useFreshness } from "../api/queries";
import type { Me } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { Icon } from "../components/Icon";
import { TipHost } from "../components/TipHost";
import { writeGate, useWritesPaused } from "../state/writeGate";
import { DataAge } from "./DataAge";
import { LookControl } from "./LookControl";
import { MeContext } from "./MeContext";
import { isCurrent, navFor } from "./nav";
import { profileLines } from "./profile";
import { SearchBox } from "./SearchBox";

export function useSignOut(): () => Promise<void> {
  const { client } = useAuth();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  return async () => {
    await client.signOut();
    queryClient.clear();
    navigate("/signin", { replace: true });
  };
}

export function Shell({ me, children }: { me: Me; children: ReactNode }) {
  const location = useLocation();
  const [open, setOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const sidebar = useRef<HTMLElement>(null);
  const signOut = useSignOut();
  const freshness = useFreshness();

  // Writes pause when either answer says maintenance is on.
  const maintenance = me.maintenance || !!freshness.data?.maintenance;
  useEffect(() => writeGate.set(maintenance), [maintenance]);
  const paused = useWritesPaused();
  useEffect(() => {
    document.documentElement.classList.toggle("has-banner", paused);
    return () => document.documentElement.classList.remove("has-banner");
  }, [paused]);

  useEffect(() => setOpen(false), [location.pathname]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        menuButton.current?.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    const first = sidebar.current?.querySelector<HTMLElement>('.sb-nav a[aria-current="page"]') ?? sidebar.current?.querySelector<HTMLElement>(".sb-nav a");
    const t = window.setTimeout(() => first?.focus(), 30);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.clearTimeout(t);
    };
  }, [open]);
  useEffect(() => {
    const mq = window.matchMedia("(min-width:1024px)");
    const onChange = (e: MediaQueryListEvent) => e.matches && setOpen(false);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const nav = navFor(me.role);
  const who = profileLines(me);

  return (
    <MeContext.Provider value={me}>
      <a className="skip" href="#main">
        Skip to content
      </a>
      {paused ? (
        <div className="banner" role="status" data-testid="maintenance-banner">
          <Icon name="info" size={14} strokeWidth={1.75} />
          <p>
            <b>Updating, back in a few minutes.</b> Changes are turned off until then; everything else works.
          </p>
        </div>
      ) : null}
      <aside className={open ? "sb open" : "sb"} id="sb" aria-label="Main menu" ref={sidebar}>
        <div className="sb-brand">
          <Link className="wm" to="/">
            <b>Persona Hub</b>
          </Link>
          <button className="sb-x" type="button" aria-label="Close menu" onClick={() => { setOpen(false); menuButton.current?.focus(); }}>
            <Icon name="x" size={18} />
          </button>
        </div>
        <nav className="sb-nav" aria-label="Main">
          {nav.main.map((item) => (
            <Link key={item.to} to={item.to} aria-current={isCurrent(item, location.pathname) ? "page" : undefined}>
              <Icon name={item.icon} size={18} />
              <span>{item.label}</span>
            </Link>
          ))}
          {nav.admin.length ? <p className="sb-sec">{nav.adminHeading}</p> : null}
          {nav.admin.map((item) => (
            <Link key={item.to} to={item.to} aria-current={isCurrent(item, location.pathname) ? "page" : undefined}>
              <Icon name={item.icon} size={18} />
              <span>{item.label}</span>
            </Link>
          ))}
        </nav>
        <div className="sb-user" data-testid="profile">
          <p className="who-n">{who.name}</p>
          <p className="who-r">{who.where}</p>
          <p className="who-s">{who.sees}</p>
          <button type="button" className="who-out" onClick={() => void signOut()}>
            Sign out
          </button>
        </div>
      </aside>
      <div className="scrim" hidden={!open} onClick={() => setOpen(false)} />
      <div className="app">
        <header className="tb">
          <button
            ref={menuButton}
            className="menu-b"
            type="button"
            aria-label="Open menu"
            aria-expanded={open}
            aria-controls="sb"
            onClick={() => setOpen(true)}
          >
            <Icon name="menu" size={18} />
          </button>
          <Link className="brand-m" to="/">
            Persona Hub
          </Link>
          <SearchBox />
          <div className="tb-r">
            <DataAge />
            <div className="ctls">
              <LookControl />
            </div>
          </div>
        </header>
        <main className="main" id="main" tabIndex={-1}>
          <div className="page enter" key={location.pathname}>
            {children}
          </div>
        </main>
      </div>
      <TipHost />
    </MeContext.Provider>
  );
}
