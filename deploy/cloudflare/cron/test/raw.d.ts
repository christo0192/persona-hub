// Vite's "?raw" import: the file's text (the tests read wrangler.toml this way).
declare module "*?raw" {
  const text: string;
  export default text;
}
