/**
 * The one small interface the app uses for sign-in. Production: Supabase Auth with Google
 * (supabaseAuth.ts). Local development and tests only: the dev sign-in (dev/devAuth.ts), which
 * production builds never contain.
 */
export interface AuthUser {
  id: string;
  email: string | null;
}

export interface AuthSession {
  user: AuthUser;
  accessToken: string;
  /** Seconds since the epoch. */
  expiresAt: number | null;
}

export type AuthListener = (session: AuthSession | null) => void;

export interface AuthClient {
  readonly kind: "supabase" | "dev";
  /** The stored session, if any (after handling a sign-in redirect). */
  getSession(): Promise<AuthSession | null>;
  /** A valid access token, refreshed when close to expiry or when forceRefresh is set. */
  getAccessToken(opts?: { forceRefresh?: boolean }): Promise<string | null>;
  /** Production: redirect to Google. Dev: sign in as the given seeded account. */
  signIn(opts?: { email?: string }): Promise<void>;
  signOut(): Promise<void>;
  onChange(listener: AuthListener): () => void;
}
