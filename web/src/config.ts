/**
 * Settings the browser holds: the Supabase project URL and its anon key (public by design).
 * Nothing else reaches the bundle.
 */
export interface AppConfig {
  supabaseUrl: string;
  supabaseAnonKey: string;
}

export function readConfig(env: Record<string, string | boolean | undefined> = import.meta.env): AppConfig {
  const supabaseUrl = String(env.VITE_SUPABASE_URL ?? "").replace(/\/+$/, "");
  const supabaseAnonKey = String(env.VITE_SUPABASE_ANON_KEY ?? "");
  return { supabaseUrl, supabaseAnonKey };
}

export function configProblem(config: AppConfig): string | null {
  if (!config.supabaseUrl || !/^https?:\/\//.test(config.supabaseUrl)) return "VITE_SUPABASE_URL is not set";
  if (!config.supabaseAnonKey) return "VITE_SUPABASE_ANON_KEY is not set";
  return null;
}
