/** Production sign-in: Supabase Auth with Google (PKCE), session stored and refreshed by supabase-js. */
import { createClient, type Session } from "@supabase/supabase-js";
import type { AppConfig } from "../config";
import type { AuthClient, AuthListener, AuthSession } from "./types";

function toSession(s: Session | null): AuthSession | null {
  if (!s) return null;
  return { user: { id: s.user.id, email: s.user.email ?? null }, accessToken: s.access_token, expiresAt: s.expires_at ?? null };
}

export function createSupabaseAuth(config: AppConfig): AuthClient {
  const client = createClient(config.supabaseUrl, config.supabaseAnonKey, {
    auth: { flowType: "pkce", persistSession: true, autoRefreshToken: true, detectSessionInUrl: true },
  });

  return {
    kind: "supabase",
    async getSession() {
      const { data } = await client.auth.getSession();
      return toSession(data.session);
    },
    async getAccessToken(opts) {
      if (opts?.forceRefresh) {
        const { data, error } = await client.auth.refreshSession();
        return error ? null : (data.session?.access_token ?? null);
      }
      // getSession refreshes the token itself when it is expired or about to expire.
      const { data } = await client.auth.getSession();
      return data.session?.access_token ?? null;
    },
    async signIn() {
      const { error } = await client.auth.signInWithOAuth({
        provider: "google",
        options: { redirectTo: `${window.location.origin}/` },
      });
      if (error) throw error;
    },
    async signOut() {
      await client.auth.signOut();
    },
    onChange(listener: AuthListener) {
      const { data } = client.auth.onAuthStateChange((_event, session) => listener(toSession(session)));
      return () => data.subscription.unsubscribe();
    },
  };
}
