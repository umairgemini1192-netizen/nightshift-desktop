import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { recordScreenshotManifestEntry } from "./manifest-helper";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCREENSHOTS_DIR = path.resolve(__dirname, "../../screenshots");

type Check = (page: Page) => Promise<void>;

/** Each delivery state the card must show truthfully, with the assertion that proves it. */
const STATES: { kind: string; check: Check }[] = [
  {
    kind: "partial",
    check: async (page) => {
      await expect(page.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "running");
      await expect(page.locator('[data-testid="ci-check-row"][data-state="passed"]')).toHaveCount(1);
      await expect(page.locator('[data-testid="ci-check-row"][data-state="running"]')).toHaveCount(1);
      await expect(page.locator('[data-testid="ci-check-row"][data-state="missing"]')).toHaveCount(1);
      await expect(page.locator('[data-step="ci"]')).not.toHaveAttribute("data-status", "done");
    },
  },
  {
    kind: "complete",
    check: async (page) => {
      await expect(page.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "complete");
      await expect(page.locator('[data-step="ci"]')).toHaveAttribute("data-status", "done");
      await expect(page.getByTestId("artifact-link")).toHaveCount(1);
    },
  },
  {
    kind: "failed",
    check: async (page) => {
      await expect(page.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "failed");
      await expect(page.locator('[data-step="ci"]')).toHaveAttribute("data-status", "failed");
    },
  },
  {
    kind: "stale",
    check: async (page) => {
      await expect(page.locator('[data-testid="ci-check-row"][data-state="stale"]')).toHaveCount(3);
      await expect(page.locator('[data-testid="ci-check-row"][data-state="passed"]')).toHaveCount(0);
    },
  },
  {
    kind: "unknown",
    check: async (page) => {
      await expect(page.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "unknown_requirements");
      await expect(page.getByText("Provider not identified").first()).toBeVisible();
    },
  },
  {
    kind: "merged",
    check: async (page) => {
      const post = page.getByTestId("ci-post-merge");
      await expect(post).toBeVisible();
      await expect(post).toContainText("2c9d3e4");
      // Only the rows on the task's own merge commit count: one required job is still missing there.
      await expect(post).toHaveAttribute("data-status", "incomplete");
    },
  },
  {
    kind: "github-actions",
    check: async (page) => {
      await expect(page.getByText("GitHub Actions").first()).toBeVisible();
      // Only the job whose artifact belongs to workflow run 777 gets a link.
      await expect(page.getByTestId("artifact-link")).toHaveCount(1);
    },
  },
  {
    kind: "release-verified",
    check: async (page) => {
      // The recorded file name is shown, but never as a direct download link.
      await expect(page.getByTestId("release-file-recorded")).toContainText("NightShift-Setup.exe");
      await expect(page.getByRole("link", { name: /releases\/download|Download NightShift/ })).toHaveCount(0);
      await expect(page.getByRole("link", { name: "Open this release on GitHub" })).toHaveAttribute(
        "href",
        "https://github.com/owner/app/releases/tag/v1.2.0",
      );
    },
  },
  {
    kind: "empty-requirements",
    check: async (page) => {
      await expect(page.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "none_configured");
      await expect(page.locator('[data-step="ci"]')).not.toHaveAttribute("data-status", "done");
      await expect(page.getByText("The merge check stops until some are set.")).toBeVisible();
    },
  },
  {
    kind: "live-failed",
    check: async (page) => {
      const live = page.getByTestId("ci-live");
      await expect(live).toHaveAttribute("data-status", "current");
      await expect(live.locator('[data-testid="ci-live-row"][data-state="failed"]')).toHaveCount(1);
      await expect(live.locator('[data-testid="ci-live-row"][data-state="running"]')).toHaveCount(1);
      await expect(live.locator('[data-testid="ci-live-row"][data-state="passed"]')).toHaveCount(1);
      // A reading is information only: the verified checks still show nothing as passed.
      await expect(page.locator('[data-testid="ci-check-row"][data-state="passed"]')).toHaveCount(0);
      await expect(page.locator('[data-step="ci"]')).not.toHaveAttribute("data-status", "done");
    },
  },
  {
    kind: "live-unavailable",
    check: async (page) => {
      await expect(page.locator('[data-testid="ci-live-row"][data-state="unavailable"]')).toHaveCount(1);
      await expect(page.getByText("Could not read CI results")).toBeVisible();
    },
  },
  {
    kind: "live-wrong-commit",
    check: async (page) => {
      await expect(page.locator('[data-testid="ci-live-row"][data-state="wrong_commit"]')).toHaveCount(1);
      await expect(page.locator('[data-testid="ci-live-row"][data-state="passed"]')).toHaveCount(0);
    },
  },
  {
    kind: "live-new-head",
    check: async (page) => {
      await expect(page.getByTestId("ci-live")).toHaveAttribute("data-status", "older_head");
      await expect(page.getByTestId("ci-live-row")).toHaveCount(0);
    },
  },
  {
    kind: "live-other-repo",
    check: async (page) => {
      await expect(page.getByTestId("ci-live")).toHaveAttribute("data-status", "other_repo");
      await expect(page.getByTestId("ci-live-row")).toHaveCount(0);
    },
  },
  {
    kind: "release-unverified",
    check: async (page) => {
      await expect(page.getByTestId("release-file-recorded")).toHaveCount(0);
      await expect(page.getByTestId("release-asset-unverified")).toBeVisible();
    },
  },
];

const VIEWPORTS = [
  { name: "1440x900", width: 1440, height: 900 },
  { name: "1024x700", width: 1024, height: 700 },
] as const;

test.beforeAll(() => {
  fs.mkdirSync(SCREENSHOTS_DIR, { recursive: true });
});

for (const state of STATES) {
  for (const vp of VIEWPORTS) {
    for (const theme of ["dark", "light"] as const) {
      test(`delivery [${state.kind}] @ ${vp.name} (${theme})`, async ({ page }) => {
        await page.setViewportSize({ width: vp.width, height: vp.height });
        await page.emulateMedia({ reducedMotion: "reduce", colorScheme: theme });
        await page.goto(`/?scenario=running&delivery=${state.kind}`, { waitUntil: "networkidle" });
        await page.locator("main h1").waitFor({ state: "visible" });
        await page.evaluate((th) => {
          localStorage.setItem("nightshift.theme", th);
          document.documentElement.dataset.theme = th;
        }, theme);

        const card = page.locator("section", { has: page.getByRole("heading", { name: "Delivery" }) }).first();
        await card.scrollIntoViewIfNeeded();
        await state.check(page);
        await page.evaluate(() => document.fonts.ready);

        const overflow = await page.evaluate(() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
        }));
        expect(
          overflow.scrollWidth,
          `Horizontal overflow on delivery (${state.kind}, ${theme}, ${vp.name})`,
        ).toBeLessThanOrEqual(overflow.clientWidth);

        const axe = await new AxeBuilder({ page }).analyze();
        const blocking = axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(
          blocking,
          `Accessibility violations on delivery (${state.kind}, ${theme}, ${vp.name}): ${JSON.stringify(
            blocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })),
          )}`,
        ).toEqual([]);

        const filename = `delivery-${state.kind}-${theme}-${vp.name}.png`;
        await page.screenshot({ path: path.join(SCREENSHOTS_DIR, filename), fullPage: true });
        recordScreenshotManifestEntry({
          screenshotsDir: SCREENSHOTS_DIR,
          filename,
          viewportOrDevice: vp.name,
          scale: "100%",
          axeViolations: blocking.length,
          overflow: overflow.scrollWidth > overflow.clientWidth,
        });
      });
    }
  }
}
