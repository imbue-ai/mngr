// The computer client on the desktop: each method is written against a
// handler of the local backend.

import type { ComputerClient } from "../../computer/client";
import type { DesktopTransport } from "../transport";
import { createDesktopAppInstall } from "./appInstall";
import { createDesktopAppSettings } from "./appSettings";
import { createDesktopBackups } from "./backups";
import { createDesktopBackupTrim } from "./backupTrim";
import { createDesktopBrowserImport } from "./browserImport";
import { createDesktopClientPermissions } from "./clientPermissions";
import { createDesktopCloudAccounts } from "./cloudAccounts";
import { createDesktopCreateAttempts } from "./createAttempts";
import { createDesktopDeviceGrants } from "./deviceGrants";
import { createDesktopDeviceResources } from "./deviceResources";
import { createDesktopFailedDestroys } from "./failedDestroys";
import { createDesktopFolderSyncs } from "./folderSyncs";
import { createDesktopHelp } from "./help";
import { createDesktopHostNames } from "./hostNames";
import { createDesktopKernelFix } from "./kernelFix";
import { createDesktopLanding } from "./landing";
import { createDesktopMasterPasswordQuestion } from "./masterPasswordQuestion";
import { createDesktopNotificationFeed } from "./notificationFeed";
import { createDesktopOnboarding } from "./onboarding";
import { createDesktopProviderRelay } from "./providerRelay";
import { createDesktopThisComputer } from "./thisComputer";
import { createDesktopWindows } from "./windows";
import { createDesktopWorkspaceSettings } from "./workspaceSettings";

export function createDesktopComputerClient(
  transport: DesktopTransport,
): ComputerClient {
  return {
    appInstall: createDesktopAppInstall(transport),
    appSettings: createDesktopAppSettings(transport),
    backups: createDesktopBackups(transport),
    backupTrim: createDesktopBackupTrim(transport),
    browserImport: createDesktopBrowserImport(transport),
    clientPermissions: createDesktopClientPermissions(transport),
    cloudAccounts: createDesktopCloudAccounts(transport),
    createAttempts: createDesktopCreateAttempts(transport),
    deviceGrants: createDesktopDeviceGrants(transport),
    deviceResources: createDesktopDeviceResources(transport),
    failedDestroys: createDesktopFailedDestroys(transport),
    folderSyncs: createDesktopFolderSyncs(transport),
    help: createDesktopHelp(transport),
    hostNames: createDesktopHostNames(transport),
    kernelFix: createDesktopKernelFix(transport),
    landing: createDesktopLanding(transport),
    masterPasswordQuestion: createDesktopMasterPasswordQuestion(transport),
    notificationFeed: createDesktopNotificationFeed(transport),
    onboarding: createDesktopOnboarding(transport),
    providerRelay: createDesktopProviderRelay(transport),
    thisComputer: createDesktopThisComputer(transport),
    windows: createDesktopWindows(transport),
    workspaceSettings: createDesktopWorkspaceSettings(transport),
  };
}
