// The user's own computer: this installation's state, and everything that
// needs this computer to carry it out. A platform with no computer of the
// user's behind it has no such client.

import type { ComputerAppInstall } from "./appInstall";
import type { ComputerAppSettings } from "./appSettings";
import type { ComputerBackups } from "./backups";
import type { ComputerBackupTrim } from "./backupTrim";
import type { ComputerBrowserImport } from "./browserImport";
import type { ComputerClientPermissions } from "./clientPermissions";
import type { ComputerCloudAccounts } from "./cloudAccounts";
import type { ComputerCreateAttempts } from "./createAttempts";
import type { ComputerDeviceGrants } from "./deviceGrants";
import type { ComputerDeviceResources } from "./deviceResources";
import type { ComputerFailedDestroys } from "./failedDestroys";
import type { ComputerFolderSyncs } from "./folderSyncs";
import type { ComputerHelp } from "./help";
import type { ComputerHostNames } from "./hostNames";
import type { ComputerKernelFix } from "./kernelFix";
import type { ComputerLanding } from "./landing";
import type { ComputerMasterPasswordQuestion } from "./masterPasswordQuestion";
import type { ComputerNotificationFeed } from "./notificationFeed";
import type { ComputerOnboarding } from "./onboarding";
import type { ComputerProviderRelay } from "./providerRelay";
import type { ComputerThisComputer } from "./thisComputer";
import type { ComputerWindows } from "./windows";
import type { ComputerWorkspaceSettings } from "./workspaceSettings";

export interface ComputerClient {
  readonly appInstall: ComputerAppInstall;
  readonly appSettings: ComputerAppSettings;
  readonly backups: ComputerBackups;
  readonly backupTrim: ComputerBackupTrim;
  readonly browserImport: ComputerBrowserImport;
  readonly clientPermissions: ComputerClientPermissions;
  readonly cloudAccounts: ComputerCloudAccounts;
  readonly createAttempts: ComputerCreateAttempts;
  readonly deviceGrants: ComputerDeviceGrants;
  readonly deviceResources: ComputerDeviceResources;
  readonly failedDestroys: ComputerFailedDestroys;
  readonly folderSyncs: ComputerFolderSyncs;
  readonly help: ComputerHelp;
  readonly hostNames: ComputerHostNames;
  readonly kernelFix: ComputerKernelFix;
  readonly landing: ComputerLanding;
  readonly masterPasswordQuestion: ComputerMasterPasswordQuestion;
  readonly notificationFeed: ComputerNotificationFeed;
  readonly onboarding: ComputerOnboarding;
  readonly providerRelay: ComputerProviderRelay;
  readonly thisComputer: ComputerThisComputer;
  readonly windows: ComputerWindows;
  readonly workspaceSettings: ComputerWorkspaceSettings;
}
