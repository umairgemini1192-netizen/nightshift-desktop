import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { InventoryTable } from "../src/modules/engines-quota/InventoryTable";
import { decisionRoleText } from "../src/modules/engines-quota/decisionRole";
import type { EngineInventoryRow } from "../src/bridge/types";

const roles = (ok: boolean, reason = "") => ({
  planner: { ok, reason },
  coder: { ok, reason },
  triage: { ok, reason },
  fixer: { ok, reason },
  reviewer: { ok, reason },
});

const rows: EngineInventoryRow[] = [
  {
    engineId: "codex", runner: "codex", provider: "openai", tier: "standard", model: "gpt-5.5",
    enabled: true, installed: true, signedIn: "Signed in", signedInOk: true, limit: "No daily limit", limitOk: true,
    ready: true, blocker: "", roles: { ...roles(true), reviewer: { ok: true, reason: "Only work openai did not write" } },
  },
  {
    engineId: "claude", runner: "claude", provider: "anthropic", tier: "gold", model: "sonnet",
    enabled: true, installed: true, signedIn: "Signed in", signedInOk: true, limit: "Daily limit used (5 of 5)", limitOk: false,
    ready: false, blocker: "Daily limit used (5 of 5)", roles: roles(false, "Daily limit used (5 of 5)"),
  },
  {
    engineId: "deepseek", runner: "claude-compatible", provider: "deepseek", tier: "economy", model: "deepseek-v4",
    enabled: true, installed: true, signedIn: "API key saved", signedInOk: true, limit: "No daily limit", limitOk: true,
    ready: true, blocker: "", roles: { ...roles(false, "Still on trial (3 of 10 practice tasks)"), coder: { ok: true, reason: "" } },
  },
];

describe("Who can do what", () => {
  it("shows each AI's checks and roles in words", () => {
    render(<InventoryTable rows={rows} names={{ codex: "Codex CLI", claude: "Claude Code" }} />);
    expect(screen.getByText("2 of 3 ready.")).toBeInTheDocument();
    const table = screen.getByRole("table");
    const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["AI", "Installed", "Signed in", "Daily limit", "Plan", "Code", "Triage", "Fix", "Review"]);

    const codex = within(table).getByRole("row", { name: /Codex CLI/ });
    expect(within(codex).getByText("Only work openai did not write")).toBeInTheDocument();
    expect(within(codex).getByText("openai · gpt-5.5")).toBeInTheDocument();

    // A blocked engine names its blocker once, in the readiness column; role cells just say No.
    const claude = within(table).getByRole("row", { name: /Claude Code/ });
    expect(within(claude).getAllByText("Daily limit used (5 of 5)")).toHaveLength(1);
    expect(within(claude).getAllByText("No")).toHaveLength(5);

    // A role-specific reason shows in that role's cell; an unknown name falls back to the id.
    const deepseek = within(table).getByRole("row", { name: /deepseek/ });
    expect(within(deepseek).getAllByText("Still on trial (3 of 10 practice tasks)")).toHaveLength(4);
  });

  it("says when the CLI picks its own model", () => {
    render(<InventoryTable rows={[{ ...rows[0], model: "" }]} names={{ codex: "Codex CLI" }} />);
    expect(screen.getByText("openai · Chosen by the CLI")).toBeInTheDocument();
  });

  it("says so when there are no engines", () => {
    render(<InventoryTable rows={[]} names={{}} />);
    expect(screen.getByText("No engines configured yet.")).toBeInTheDocument();
  });
});

describe("decisionRoleText", () => {
  it("names role, provider and model, and stays empty for old decisions", () => {
    expect(decisionRoleText({ role: "reviewer", provider: "anthropic", model: "sonnet" })).toBe("Review · anthropic · sonnet");
    expect(decisionRoleText({ role: "implementer", provider: "", model: "gpt-5" })).toBe("Coding · gpt-5");
    expect(decisionRoleText({ role: "", provider: "openai", model: "x" })).toBe("");
    expect(decisionRoleText({})).toBe("");
  });
});

describe("Engines page keeps the table current", () => {
  it("fetches the table again after a budget change", async () => {
    const { fireEvent, waitFor } = await import("@testing-library/react");
    const { MemoryRouter } = await import("react-router-dom");
    const { useAppStore } = await import("../src/app/store");
    const { MockBridge } = await import("../src/bridge/mockBridge");
    const { default: EnginesQuotaPage } = await import("../src/modules/engines-quota/Page");
    const bridge = new MockBridge("idle");
    const calls: string[] = [];
    const real = bridge.call.bind(bridge);
    bridge.call = (async (method: string, args?: unknown) => {
      calls.push(method);
      return real(method as never, args as never);
    }) as typeof bridge.call;
    useAppStore.setState({ bridge });

    render(
      <MemoryRouter>
        <EnginesQuotaPage />
      </MemoryRouter>,
    );
    const slider = await screen.findByLabelText("Weekly budget cap for Codex CLI");
    await waitFor(() => expect(calls.filter((c) => c === "engines.inventory")).toHaveLength(1));
    fireEvent.change(slider, { target: { value: "50" } });
    await waitFor(() => expect(calls.filter((c) => c === "engines.inventory")).toHaveLength(2));
  });
});
