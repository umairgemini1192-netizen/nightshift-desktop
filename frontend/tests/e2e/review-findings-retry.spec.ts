import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { recordScreenshotManifestEntry } from "./manifest-helper";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCREENSHOTS_DIR = path.resolve(__dirname, "../../screenshots");

test.beforeAll(() => {
  fs.mkdirSync(SCREENSHOTS_DIR, { recursive: true });
});

for (const theme of ["dark", "light"] as const) {
  test(`mission-control [review-findings-blocked] (${theme})`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: theme });
    await page.goto("/?scenario=review-findings-blocked", { waitUntil: "networkidle" });
    await page.locator("main h1").waitFor({ state: "visible" });

    await page.evaluate((th) => {
      localStorage.setItem("nightshift.theme", th);
      document.documentElement.dataset.theme = th;
    }, theme);

    await page.getByTestId("attention-indicator").click();
    await expect(page.getByText("Phase jarvis-j2-0 stopped on review findings")).toBeVisible();
    const retryBtn = page.getByRole("button", { name: "Retry with review fixes" });
    await expect(retryBtn).toBeVisible();

    const fileName = `mission-control-review-findings-blocked-${theme}.png`;
    await page.screenshot({ path: path.join(SCREENSHOTS_DIR, fileName), fullPage: true });

    const a11y = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
      .analyze();
    expect(a11y.violations).toEqual([]);

    recordScreenshotManifestEntry({
      screenshotsDir: SCREENSHOTS_DIR,
      filename: fileName,
      viewportOrDevice: "1440x900",
      scale: "100%",
      axeViolations: a11y.violations.length,
      overflow: false,
    });

    await retryBtn.click();
    await expect(page.getByText("Phase re-queued for review fixes")).toBeVisible();
  });
}
