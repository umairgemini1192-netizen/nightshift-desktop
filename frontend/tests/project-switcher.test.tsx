import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ProjectSwitcher } from "../src/app/ProjectSwitcher";

const projects = [
  { id: "me/nightshift-desktop", name: "me/nightshift-desktop", repo: "me/nightshift-desktop" },
  { id: "me/drivelift-android", name: "me/drivelift-android", repo: "me/drivelift-android" },
];

describe("ProjectSwitcher", () => {
  it("switches project with two clicks and no keyboard", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(<ProjectSwitcher projects={projects} activeProjectId="me/nightshift-desktop" onSelect={onSelect} />);

    const trigger = screen.getByTestId("project-switcher");
    expect(trigger).toHaveTextContent("nightshift-desktop");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();

    await user.click(trigger);
    expect(screen.getByRole("option", { name: /nightshift-desktop/ })).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("option", { name: /drivelift-android/ }));

    expect(onSelect).toHaveBeenCalledWith("me/drivelift-android");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("closes on outside click or Escape without changing project", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(
      <div>
        <p>outside</p>
        <ProjectSwitcher projects={projects} activeProjectId="me/nightshift-desktop" onSelect={onSelect} />
      </div>,
    );
    await user.click(screen.getByTestId("project-switcher"));
    await user.click(screen.getByText("outside"));
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("project-switcher"));
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("project-switcher"));
    await user.click(screen.getByRole("option", { name: /nightshift-desktop/ }));
    expect(onSelect).not.toHaveBeenCalled();
  });
});
