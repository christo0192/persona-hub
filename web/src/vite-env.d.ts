/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_SUPABASE_URL?: string;
  readonly VITE_SUPABASE_ANON_KEY?: string;
  /** "1" turns on the dev sign-in in development and test modes; ignored in production builds. */
  readonly VITE_DEV_SIGNIN?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
