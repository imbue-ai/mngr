// The loop by which a client writes something the connector stores for more
// than one writer.
//
// A workspace record and an account document each have several writers:
// every desktop signed in to the account, and the web client. Each holds a
// copy that can be stale, so a write is built on the copy the writer holds,
// sent at the next revision, and built again on the copy the connector
// answers when it refuses the write because the stored one moved. What was
// built before a refusal is never sent again.
//
// The desktop backend's twin of this loop is
// imbue/minds/desktop_client/rebuilt_write.py.

/** How many times a refused write is built again on the copy the refusal
 * answered. */
export const REWRITE_LIMIT = 3;

/** What one write came to: how it ended, or the copy the connector refused
 * it for, which the next write is built on. */
export type WriteAttempt<Stored, Result> =
  | { readonly kind: "ENDED"; readonly result: Result }
  | { readonly kind: "MOVED"; readonly stored: Stored };

export function ended<Result>(result: Result): WriteAttempt<never, Result> {
  return { kind: "ENDED", result };
}

export function moved<Stored>(stored: Stored): WriteAttempt<Stored, never> {
  return { kind: "MOVED", stored };
}

/** Make a write, building it again each time the connector refuses it for a
 * copy that moved.
 *
 * `attemptWrite` builds one write on the copy it is handed and sends it,
 * given also how many writes were refused before it. `stillMoving` answers
 * what the write came to when the stored copy is still moving after
 * `REWRITE_LIMIT` rebuilt writes. */
export async function writeRebuildingOnRefusal<Stored, Result>(
  stored: Stored,
  attemptWrite: (
    current: Stored,
    refusalCount: number,
  ) => WriteAttempt<Stored, Result> | Promise<WriteAttempt<Stored, Result>>,
  stillMoving: () => Result,
): Promise<Result> {
  let current = stored;
  for (let refusalCount = 0; refusalCount <= REWRITE_LIMIT; refusalCount++) {
    const attempt = await attemptWrite(current, refusalCount);
    if (attempt.kind === "ENDED") return attempt.result;
    current = attempt.stored;
  }
  return stillMoving();
}
