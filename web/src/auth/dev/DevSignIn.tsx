/**
 * DEV ONLY. Pick one of the seeded synthetic accounts and sign in through the local dev stack.
 * Never part of a production build (see devAuth.ts).
 */
import { useEffect, useId, useState, type FormEvent } from "react";
import { readConfig } from "../../config";
import { useAuth } from "../AuthProvider";
import { listDevUsers, type DevUser } from "./devAuth";

if (import.meta.env.MODE === "production") {
  throw new Error("The dev sign-in is not available in a production build.");
}

const GROUPS: { role: DevUser["role"]; label: string }[] = [
  { role: "pa", label: "PA" },
  { role: "manager", label: "Manager" },
  { role: "leadership", label: "Leadership" },
  { role: "admin", label: "Admin" },
  { role: "none", label: "No role" },
];

export default function DevSignIn() {
  const { client } = useAuth();
  const id = useId();
  const [users, setUsers] = useState<DevUser[] | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listDevUsers(readConfig())
      .then((u) => {
        setUsers(u);
        setEmail((e) => e || u[0]?.email || "");
      })
      .catch(() => setLoadError(true));
  }, []);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!email) return;
    setBusy(true);
    setError(null);
    try {
      await client.signIn({ email });
    } catch {
      setError("The dev stack refused this account.");
      setBusy(false);
    }
  };

  return (
    <div className="card solo-card" data-testid="dev-signin">
      <form className="card-b solo-b" onSubmit={submit}>
        <h1 tabIndex={-1}>Dev sign-in</h1>
        <p className="muted">Local development only. Pick a seeded synthetic account.</p>
        {loadError ? (
          <p className="err" role="alert">
            The dev stack is not running. Start it from the repository root with
            <code className="mono"> python tools/devstack/devstack.py start</code>, then reload.
          </p>
        ) : (
          <>
            <label className="flabel mt16" htmlFor={id}>
              Seeded account
            </label>
            <select id={id} value={email} onChange={(e) => setEmail(e.target.value)} disabled={!users} className="solo-sel">
              {GROUPS.map((g) => {
                const list = (users ?? []).filter((u) => u.role === g.role);
                return list.length ? (
                  <optgroup key={g.role} label={g.label}>
                    {list.map((u) => (
                      <option key={u.email} value={u.email}>
                        {u.name ? `${u.name}, ${u.email}` : u.email}
                      </option>
                    ))}
                  </optgroup>
                ) : null;
              })}
            </select>
            {error ? (
              <p className="err" role="alert">
                {error}
              </p>
            ) : null}
            <div className="acts mt16">
              <button type="submit" className="btn btn-p" disabled={busy || !email}>
                Sign in
              </button>
            </div>
          </>
        )}
      </form>
    </div>
  );
}
