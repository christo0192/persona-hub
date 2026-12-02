import type { ReactNode } from "react";

/** A page outside the shell (sign-in, no access): brand on top, one centred panel. */
export function SoloLayout({ children }: { children: ReactNode }) {
  return (
    <div className="solo">
      <p className="solo-brand">Persona Hub</p>
      <main className="solo-main" id="main" tabIndex={-1}>
        {children}
      </main>
    </div>
  );
}
