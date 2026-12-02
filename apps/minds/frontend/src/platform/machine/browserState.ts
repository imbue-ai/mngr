import type { ClientResult } from "../result";
import type {
  BrowserStateExportAnswer,
  BrowserStateExportBody,
  BrowserStateImportAnswer,
  BrowserStateImportBody,
} from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import {
  isBrowserStateExportAnswer,
  isBrowserStateImportAnswer,
} from "./shapes";

/** The browser a workspace's machine keeps between sign-ins, where its owner
 * chose that it keeps one. Only a machine's own doorway serves these: the
 * browser of the user's own computer is never handed out. */
export interface MachineBrowserState {
  /** The state the machine keeps, encrypted under the key given, and the
   * owner's choice about keeping one. It changes nothing. */
  export(
    workspaceId: string,
    body: BrowserStateExportBody,
  ): Promise<ClientResult<BrowserStateExportAnswer>>;
  /** Have the machine keep the state given in place of the one it had, or
   * keep none, and record that as the owner's choice. */
  import(
    workspaceId: string,
    body: BrowserStateImportBody,
  ): Promise<ClientResult<BrowserStateImportAnswer>>;
}

export function createMachineBrowserState(
  sender: OperationSender,
): MachineBrowserState {
  return {
    export: async (workspaceId, body) =>
      readAnswer(
        await sender.send(workspaceId, "browser-state.export", body),
        isBrowserStateExportAnswer,
      ),
    import: async (workspaceId, body) =>
      readAnswer(
        await sender.send(workspaceId, "browser-state.import", body),
        isBrowserStateImportAnswer,
      ),
  };
}
