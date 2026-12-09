export interface UiScale {
  /** The desktop scale, --ui-scale in tokens.css (for example 0.8). */
  scale: number;
  /** The real viewport width from which the scale applies (for example 1024). */
  from: number;
}
export declare function readUiScale(css: string): UiScale;
export declare function scaledMin(px: number, s: UiScale): number;
export declare function scaledMax(px: number, s: UiScale): number;
export declare function scaleMediaQuery(params: string, s: UiScale): string;
export declare function uiScaleMedia(s: UiScale): {
  postcssPlugin: string;
  Once(root: unknown): void;
};
