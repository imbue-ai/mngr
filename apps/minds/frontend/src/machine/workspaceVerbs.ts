// The verbs of the Studio API an agent of one workspace may be granted to act
// on others with. The catalog is the app's own, so the front end holds it;
// `workspaceVerbs.test.ts` holds this table to the file the gateway's
// extension reads (`libs/mngr_latchkey/.../extensions/workspace_permissions.json`).

export interface WorkspaceVerb {
  /** The permission's name in a policy. */
  permission: string;
  displayName: string;
  description: string;
  /** Whether the verb is granted for one target workspace at a time. */
  isTargeted: boolean;
}

/** In the order the pages list them. */
export const WORKSPACE_VERBS: readonly WorkspaceVerb[] = [
  {
    permission: "minds-workspaces-read",
    displayName: "List and read workspaces",
    description:
      "List all workspaces and read their detail, version, size, and backup catalog, and list the cloud connections a workspace can be created on. Applies to all workspaces (listing is not per-workspace).",
    isTargeted: false,
  },
  {
    permission: "minds-workspaces-create",
    displayName: "Create workspaces",
    description: "Create new workspaces.",
    isTargeted: false,
  },
  {
    permission: "minds-workspaces-destroy",
    displayName: "Destroy a workspace",
    description: "Permanently destroy the selected workspace.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-lifecycle",
    displayName: "Start/stop a workspace",
    description: "Start or stop the selected workspace's host.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-backups-export",
    displayName: "Export a workspace's backups",
    description: "Export a backup snapshot of the selected workspace.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-ssh",
    displayName: "Establish SSH access to a workspace",
    description: "Establish SSH access into the selected workspace.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-backups-manage",
    displayName: "Update a workspace's backup service",
    description:
      "Update the selected workspace's backup service, and cancel a waiting update or restore. Turning backups on or off, choosing where they go, and backup verification are done in Imbue Studio's window, not by an agent.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-update",
    displayName: "Update a workspace",
    description: "Update the selected workspace's settings (color, account association, timezone).",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-account-settings",
    displayName: "Change account keybindings from a workspace",
    description:
      "Save the selected workspace's keyboard shortcut changes to its account, so they apply in every workspace.",
    isTargeted: true,
  },
  {
    permission: "minds-workspaces-recover",
    displayName: "Recover a workspace",
    description:
      "Check the selected workspace's health, restart its services or host, or resize its machine and restart it.",
    isTargeted: true,
  },
];
