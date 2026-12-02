import { expect, type Page } from "@playwright/test";

/** Sign in through the dev sign-in page as a seeded account and wait for the app to settle. */
export async function signIn(page: Page, email: string, path = "/"): Promise<void> {
  await page.goto(`/signin?next=${encodeURIComponent(path)}`);
  const select = page.getByLabel("Seeded account");
  await expect(select).toBeEnabled();
  await select.selectOption(email);
  await page.getByRole("button", { name: "Sign in" }).click();
}

/** Elements whose text is cut off: wider content than box where overflow hides it. */
export async function clippedText(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const out: string[] = [];
    for (const el of Array.from(document.querySelectorAll<HTMLElement>("body *"))) {
      if (!el.offsetParent && getComputedStyle(el).position !== "fixed") continue;
      if (el.children.length && !Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent?.trim())) continue;
      const s = getComputedStyle(el);
      // Visually hidden text for screen readers (the .vh pattern) is clipped on purpose.
      if (s.clip !== "auto" && s.clip !== "" && el.getBoundingClientRect().width <= 1) continue;
      const hides = s.overflowX === "hidden" || s.overflowX === "clip" || s.textOverflow === "ellipsis";
      if (!hides) continue;
      if (el.scrollWidth > el.clientWidth + 1) out.push(`${el.tagName.toLowerCase()}.${el.className}: ${el.textContent?.trim().slice(0, 60)}`);
    }
    // Text that runs out of its cell or past the viewport counts too.
    const vw = document.documentElement.clientWidth;
    if (document.documentElement.scrollWidth > vw + 1) out.push(`page scrolls sideways (${document.documentElement.scrollWidth} > ${vw})`);
    // Chart axis labels that run into each other (the .ax tick labels of the ranked bars).
    for (const ax of Array.from(document.querySelectorAll<HTMLElement>(".ax"))) {
      const boxes = Array.from(ax.children).map((c) => ({ text: c.textContent ?? "", r: c.getBoundingClientRect() }));
      for (let i = 1; i < boxes.length; i++) {
        const a = boxes[i - 1];
        const b = boxes[i];
        if (a && b && a.r.right > b.r.left - 2) out.push(`axis labels overlap: "${a.text}" and "${b.text}"`);
      }
    }
    return out;
  });
}
