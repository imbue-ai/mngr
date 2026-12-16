// The module that speaks the embed contract with a workspace's frame, bundled
// from the one file the backend also serves to workspaces: there is a single
// source for both sides of the boundary (apps/minds/docs/embed-contract.md).

import * as contractModule from "../../imbue/minds/desktop_client/static/embed_contract.js";

/** What the front end uses of the contract's module. */
export interface EmbedContractModule {
  OPEN_REQUEST_MODAL: string;
  OPEN_HELP: string;
  OPEN_AI_KEYS_PAGE: string;
  OPEN_AI_KEYS_ACK: string;
  BRING_APP_TO_FRONT: string;
  PROVIDER_SIGN_IN: string;
  PROVIDER_SIGN_IN_ACK: string;
  PROVIDER_SIGN_IN_END: string;
  OPEN_SHARE_SETTINGS: string;
  CLOSE_ACTIVE_TAB: string;
  PERMISSION_RESOLUTIONS: string;
  FOCUS_CHAT: string;
  WORKSPACE_READY: string;
  CHAT_ON_SCREEN: string;
  PROVIDER_CHOOSER_ON_SCREEN: string;
  FIRST_RUN_PROVIDER_STEP: string;
  FIRST_RUN_EXIT_COVER_MS: number;
  POP_OUT_WINDOW: string;
  WINDOW_DRAG_STARTED: string;
  WINDOW_DRAG_ENDED: string;
  DETACHED_WINDOWS: string;
  EMBEDDER_CAPABILITIES: string;
  REATTACH_WINDOW: string;
  TEAR_OUT: string;
  OPEN_LINK: string;
  OPEN_EXTERNAL: string;
  IMMERSIVE_REQUEST: string;
  IMMERSIVE_CHANGED: string;
  TITLEBAR_WANTED: string;
  OPEN_LOCAL_FILES: string;
  OPEN_WORKSPACE_SETTINGS: string;
  HIGHLIGHT_CHROME: string;
  LOCATE_CHROME_ANCHOR: string;
  CHROME_ANCHOR_BOX: string;
  WORKSPACE_COLOR: string;
  REQUEST_MICROPHONE: string;
  CHROME_ANCHORS: readonly string[];
  REQUEST_ID_PATTERN: RegExp;
  createEmbedderEndpoint(options: {
    getFrameWindow: () => Window | null;
    isExpectedOrigin: (origin: string) => boolean;
    handlers: Record<string, (message: Record<string, unknown>) => void>;
  }): {
    send(type: string, payload?: Record<string, unknown>): void;
    dispose(): void;
  };
}

export const embedContract: EmbedContractModule = contractModule;
