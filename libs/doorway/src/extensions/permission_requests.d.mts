import type { ExtensionHandler } from 'latchkey';

declare const handler: ExtensionHandler;
export default handler;

/** Ends the follow streams the extension keeps open. */
export function stop(): void;
