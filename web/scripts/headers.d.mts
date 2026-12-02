export declare const ORIGIN_PLACEHOLDER: string;
export declare function supabaseOrigin(url: string | undefined | null): string;
export declare function renderHeaders(template: string, origin: string): string;
export interface HeaderRule {
  pattern: string;
  headers: [string, string][];
}
export declare function parseHeaders(text: string): HeaderRule[];
export declare function headersFor(rules: HeaderRule[], pathname: string): Map<string, string>;
export interface RedirectRule {
  from: string;
  to: string;
  status: number;
}
export declare function parseRedirects(text: string): RedirectRule[];
export declare function redirectFor(rules: RedirectRule[], pathname: string): RedirectRule | null;
