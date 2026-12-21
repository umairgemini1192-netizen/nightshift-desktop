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

test("mission-control [review-fix-blocked] shows one-click retry and passes a11y", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "dark" });

  await page.goto("/?scenario=review-fix-blocked", { waitUntil: "networkidle" });
  await page.locator("main h1").waitFor({ state: "visible" });

  const indicator = page.getByTestId("attention-indicator");
  await expect(indicator).toBeVisible();
  await indicator.click();

  await expect(page.getByText("Phase jarvis-j2-0 stopped after review findings")).toBeVisible();
  const retryButton = page.getByRole("button", { name: "Retry review fixes" });
  await expect(retryButton).toBeVisible();

  const axe = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  const serious = axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(serious).toEqual([]);

  const shotPath = path.join(SCREENSHOTS_DIR, "mission-control-review-fix-blocked-1440x900-dark.png");
  await page.screenshot({ path: shotPath, fullPage: true });
  recordScreenshotManifestEntry({
    screenshotsDir: SCREENSHOTS_DIR,
    filename: "mission-control-review-fix-blocked-1440x900-dark.png",
    viewportOrDevice: "1440x900",
    scale: "100%",
    axeViolations: serious.length,
    overflow: false,
  });
});
