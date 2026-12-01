import type { ModuleManifest } from "../../app/moduleTypes";

export const manifest: ModuleManifest = {
  id: "lessons",
  title: "Lessons",
  icon: "ListChecks",
  order: 56,
  route: "/lessons",
  section: "tools",
  page: () => import("./Page"),
};
