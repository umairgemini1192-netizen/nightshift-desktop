import type { ModuleManifest } from "../../app/moduleTypes";

export const manifest: ModuleManifest = {
  id: "ledger", title: "Time & errors", icon: "Clock", order: 57,
  route: "/ledger", section: "tools", page: () => import("./Page"),
};
