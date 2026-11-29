// What this platform can do. A capability is a named boolean for a group of
// features that needs a part of the adapter, or a facility of the shell,
// which a platform may lack. A view asks for the capability it needs and
// never for the platform it is on.
//
// A capability says what the platform can do. What can be done with one
// workspace (it is shared with the account, or its provider has no lifecycle
// here) is state, and stays in the stores.

export interface Capabilities {
  /** The adapter has a computer client: this computer's own features exist. */
  readonly hasComputer: boolean;
  /** Workspaces can exist under no account. */
  readonly hasDeviceAccount: boolean;
  /** More than one account can be signed in at once. */
  readonly hasMultipleAccounts: boolean;
  /** The account a page is for is changed on a sign-in page of its own,
   * which the browser leaves for and comes back from as the account chosen
   * there. */
  readonly hasAccountChoicePage: boolean;
  /** A workspace can be created on this computer or on a cloud account of the user's own. */
  readonly hasLocalProviders: boolean;
  /** A workspace's backups can be listed, restored and exported. */
  readonly hasBackupBrowsing: boolean;
  /** A workspace's permissions can be read and changed. */
  readonly hasMachinePermissions: boolean;
  /** A workspace can be signed in to a third-party service. */
  readonly hasServiceSignIn: boolean;
  /** The app updates itself. */
  readonly hasAppUpdates: boolean;
  /** A create, a restart and a destroy deliver the lines of their output beside their steps. */
  readonly hasOperationLogs: boolean;
  /** Where a workspace's backups go can be chosen and changed. */
  readonly hasBackupDestinationChoice: boolean;
  /** A workspace can be given web access, and have it taken away. */
  readonly hasPublishing: boolean;
  /** A create names the repository and the branch its workspace is made
   * from. Without it a new workspace is made from the template its release
   * channel names. */
  readonly hasTemplateChoice: boolean;
  /** The release channel a new workspace is created on is this client's own
   * to choose. Without it the build decides. */
  readonly hasCreateChannelChoice: boolean;
  readonly canQuitApp: boolean;
  readonly canRelaunchApp: boolean;
  readonly canPopOut: boolean;
  readonly canConfigureShortcuts: boolean;
  readonly canOpenFullDiskAccessSettings: boolean;
  readonly opensExternalLinks: boolean;
}
