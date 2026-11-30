// The install page (GET /install?git_url=...&branch=...): where an App link
// (imbue-studio://install) lands. It is the repository-link stepper of
// CreateTemplatePage.ts for an app: a new workspace with the app in it, or the
// app added to a running workspace, both behind the same trust acknowledgment.

import type m from "mithril";
import { repositoryLinkStepper } from "./CreateTemplatePage";

export const InstallAppPage: m.ClosureComponent = () => repositoryLinkStepper("app");
