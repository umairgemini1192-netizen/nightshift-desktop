import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import LessonsPage from "../src/modules/lessons/Page";

function mount(scenario: "running" | "empty" | "failure" = "running") {
  const bridge = new MockBridge(scenario);
  const spy = vi.spyOn(bridge, "call");
  useAppStore.setState({ bridge });
  render(<LessonsPage />);
  return spy;
}
describe("Lessons", () => {
  it("shows loading, list and no delete control", async () => {
    mount();
    expect(screen.getAllByRole("status").length).toBeGreaterThan(0);
    expect(await screen.findByText("Check the exact commit before merging.")).toBeInTheDocument();
    expect(screen.getByText("No occurrences recorded yet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /delete/i })).not.toBeInTheDocument();
  });
  it("shows an empty state", async () => {
    mount("empty");
    expect(await screen.findByText("No lessons found")).toBeInTheDocument();
  });
  it("shows errors and retry", async () => {
    mount("failure");
    expect(await screen.findByText("Could not load lessons")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
  it("filters by kind and tag", async () => {
    const spy = mount();
    const user = userEvent.setup();
    await screen.findByText("Check the exact commit before merging.");
    await user.click(screen.getByRole("combobox", { name: "Status" }));
    await user.click(screen.getByRole("option", { name: "Check" }));
    await waitFor(() => expect(screen.queryByText("Check the exact commit before merging.")).not.toBeInTheDocument());
    await user.type(screen.getByRole("textbox", { name: "Tag" }), "release");
    await user.click(screen.getByRole("button", { name: "Apply tag filter" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("lessons.list", { status: "active", tag: "release" }));
    expect(await screen.findByText("Verify the build artifact.")).toBeInTheDocument();
  });
  it("requires a reason and confirms owner approval", async () => {
    const spy = mount();
    const user = userEvent.setup();
    await screen.findByText("Check the exact commit before merging.");
    await user.click(screen.getAllByRole("button", { name: "Request archive" })[0]);
    await user.click(screen.getByRole("button", { name: "Submit request" }));
    expect(screen.getByText("Enter your name and a reason.")).toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Your name" }), "Requester");
    await user.type(screen.getByRole("textbox", { name: "Reason for archive" }), "Outdated");
    await user.click(screen.getByRole("button", { name: "Submit request" }));
    expect(await screen.findByText("Awaiting approval")).toBeInTheDocument();
    expect(spy).toHaveBeenCalledWith("lessons.requestArchive", { lessonId: "lesson-1", requestedBy: "Requester" });
    await user.type(screen.getByRole("textbox", { name: "Owner name" }), "Owner");
    await user.click(screen.getByRole("button", { name: "Approve archive" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Approve archive" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("lessons.approveArchive", { requestId: "request-1", owner: "Owner" }));
    await waitFor(() => expect(screen.queryByText("Check the exact commit before merging.")).not.toBeInTheDocument());
  });
});
