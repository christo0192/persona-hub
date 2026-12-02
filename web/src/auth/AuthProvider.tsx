import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import type { AuthStatus } from "./guard";
import type { AuthClient, AuthSession } from "./types";

interface AuthState {
  client: AuthClient;
  session: AuthSession | null;
  status: AuthStatus;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ client, children }: { client: AuthClient; children: ReactNode }) {
  const [session, setSession] = useState<AuthSession | null>(null);
  const [status, setStatus] = useState<AuthStatus>("loading");

  useEffect(() => {
    let live = true;
    const apply = (s: AuthSession | null) => {
      if (!live) return;
      setSession(s);
      setStatus(s ? "signed_in" : "signed_out");
    };
    client.getSession().then(apply, () => apply(null));
    const off = client.onChange(apply);
    return () => {
      live = false;
      off();
    };
  }, [client]);

  const value = useMemo(() => ({ client, session, status }), [client, session, status]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const v = useContext(AuthContext);
  if (!v) throw new Error("useAuth outside AuthProvider");
  return v;
}
