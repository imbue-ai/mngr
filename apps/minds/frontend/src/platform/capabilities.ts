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
  /** A workspace can be restored to one of its backups. */
  readonly hasBackupRestore: boolean;
  /** The workspace's backup service can be checked and repaired, the check
   * turned on and off, and the backups at a previous destination, and those
   * of a workspace that is not running, read: what this computer does with
   * its own copy of a workspace's credentials. */
  readonly hasBackupServiceCheck: boolean;
  /** A workspace's permissions can be read and changed. */
  readonly hasMachinePermissions: boolean;
  /** The client has a browser to sign a workspace in to a third-party
   * service with. Without one a service is connected by typing its
   * credentials in, where it takes any. */
  readonly hasServiceSignIn: boolean;
  /** The app updates itself. */
  readonly hasAppUpdates: boolean;
  /** A create, a restart and a destroy deliver the lines of their output beside their steps. */
  readonly hasOperationLogs: boolean;
  /** A create names where its workspace's backups go. Without it a new
   * workspace backs up to Imbue Cloud's storage, and where they go is
   * changed afterwards on the workspace's Backup page, as on every platform. */
  readonly hasBackupDestinationChoice: boolean;
  /** A workspace can be given web access, and have it taken away. */
  readonly hasPublishing: boolean;
  /** What a workspace's pages may use of the user's computer (the microphone)
   * is decided per workspace and kept in the account, so an answer follows it
   * to every browser (specs/workspace-microphone-permission, D19). Without it
   * the desktop app's gate decides, from what each computer keeps. */
  readonly keepsClientPermissionsInAccount: boolean;
  /** A create names the repository and the branch its workspace is made
   * from. Without it a new workspace is made from the template its release
   * channel names. */
  readonly hasTemplateChoice: boolean;
  /** The release channel a new workspace is created on is this client's own
   * to choose. Without it the build decides. */
  readonly hasCreateChannelChoice: boolean;
  /** An account's key is held only until the page is closed unless the user
   * asks for it to be remembered on the device. Without it the key is always
   * kept on the device. */
  readonly hasKeyRememberChoice: boolean;
  /** Whether the client reports its errors is the signed-in account's own
   * choice, which the page asks for and Settings changes. Without it the
   * choice belongs to the app's own settings. */
  readonly hasAccountReportingChoice: boolean;
  /** A bug report can be filed by hand: the platform has somewhere to send
   * one. */
  readonly hasBugReports: boolean;
  /** The desktop app is downloaded from a page of the site that served this
   * client (`account.sessions.desktopDownloadUrl`). Without it the client is
   * the desktop app's own. */
  readonly hasDesktopDownloadPage: boolean;
  readonly canQuitApp: boolean;
  readonly canRelaunchApp: boolean;
  readonly canPopOut: boolean;
  readonly canConfigureShortcuts: boolean;
  readonly canOpenFullDiskAccessSettings: boolean;
  readonly opensExternalLinks: boolean;
}
