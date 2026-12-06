import { useEffect, useRef, useState } from "react";
import type { ProjectSummary } from "../bridge";
import { Icon } from "../design";

/** "owner/repo" -> "repo"; anything else is shown as is. */
function shortProjectName(project: ProjectSummary): string {
  const name = project.name || project.id;
  const slash = name.lastIndexOf("/");
  return slash >= 0 ? name.slice(slash + 1) : name;
}

export interface ProjectSwitcherProps {
  projects: ProjectSummary[];
  activeProjectId: string | null | undefined;
  onSelect: (projectId: string) => void;
}

/**
 * Project picker that works with one click or tap. The native <select> opened a separate system
 * popup that was hard to hit inside the app window; this keeps the list in the page.
 */
export function ProjectSwitcher({ projects, activeProjectId, onSelect }: ProjectSwitcherProps) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const active = projects.find((p) => p.id === activeProjectId) ?? null;

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        buttonRef.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const choose = (projectId: string) => {
    setOpen(false);
    buttonRef.current?.focus();
    if (projectId !== activeProjectId) onSelect(projectId);
  };

  if (projects.length === 0) {
    return (
      <span className="inline-flex h-btn-sm items-center gap-2 rounded-md border border-border-subtle bg-surface-raised px-3 text-sm text-text-muted">
        <Icon name="FolderGit2" size={16} />
        No project connected
      </span>
    );
  }

  return (
    <div ref={rootRef} className="pywebview-no-drag relative">
      <button
        ref={buttonRef}
        type="button"
        data-testid="project-switcher"
        aria-label={`Active project: ${active ? shortProjectName(active) : "none"}. Change project`}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="inline-flex h-btn-sm max-w-xs items-center gap-2 rounded-md border border-border-subtle bg-surface-raised px-3 text-sm text-text-primary transition-colors duration-fast hover:border-border-strong focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring"
      >
        <Icon name="FolderGit2" size={16} className="shrink-0 text-text-muted" />
        <span className="truncate font-medium">{active ? shortProjectName(active) : "Choose a project"}</span>
        <Icon name="ChevronDown" size={16} className="shrink-0 text-text-muted" />
      </button>

      {open && (
        <ul
          role="listbox"
          aria-label="Projects"
          className="absolute left-0 top-full z-40 mt-1 flex max-h-96 min-w-full flex-col gap-1 overflow-y-auto rounded-md border border-border-strong bg-surface-raised p-1"
        >
          {projects.map((project) => {
            const selected = project.id === activeProjectId;
            return (
              <li key={project.id} role="none">
                <button
                  type="button"
                  role="option"
                  aria-selected={selected}
                  data-testid={`project-option-${shortProjectName(project)}`}
                  onClick={() => choose(project.id)}
                  className={`flex w-full items-center gap-3 rounded-sm px-3 py-2 text-left transition-colors duration-instant ${
                    selected ? "bg-accent-primary-soft text-accent-primary" : "text-text-primary hover:bg-surface-elevated"
                  }`}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">{shortProjectName(project)}</span>
                    <span className="block truncate text-xs text-text-secondary">{project.repo}</span>
                  </span>
                  {selected && <Icon name="Check" size={16} className="shrink-0 text-accent-primary" />}
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
