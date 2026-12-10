/**
 * The topic of an item: its taxonomy category's label in bold, or a muted "Untagged" when it has no
 * category. `text` shows given words instead (a promise, an advisor factor's own label).
 */
import { useTaxonomyLabels } from "../../../api/queries";

export function useLabel(): (code: string | null | undefined) => string | null {
  const { labels } = useTaxonomyLabels();
  return (code) => (code ? (labels.get(code) ?? code) : null);
}

export function Topic({ code, text }: { code?: string | null; text?: string | null }) {
  const label = useLabel();
  const words = text ?? label(code);
  return words ? <span className="cat">{words}</span> : <span className="cat cat-none">Untagged</span>;
}
