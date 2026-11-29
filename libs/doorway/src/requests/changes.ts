import type * as http from 'node:http';

import { REQUESTS_FOLLOW_PATH } from '../operations/types.js';
import { sendOwnerError, type OwnerRoute } from '../owner.js';

// How often a stream with nothing to say is written a blank line. Whoever
// follows tells a stream that is quiet from one that is gone by these, and
// gets a moment to stop following at each.
const QUIET_LINE_INTERVAL_MILLISECONDS = 2_000;

/**
 * Saying that the requests of a host changed, on the user's own computer: a
 * machine says so of its own, and the doorway of the computer says so of the
 * workspaces on it. Whoever follows reads the host's requests again, so a
 * line names the host and nothing of the change.
 *
 * Nothing is kept for a follower that is not there: one that starts
 * following reads every host once, for what changed before it did.
 */
export class RequestChangeFeed {
  private readonly followers = new Set<http.ServerResponse>();
  private readonly quietLineIntervalMilliseconds: number;
  private quietLineTimer: NodeJS.Timeout | null = null;

  constructor(quietLineIntervalMilliseconds: number = QUIET_LINE_INTERVAL_MILLISECONDS) {
    this.quietLineIntervalMilliseconds = quietLineIntervalMilliseconds;
  }

  /** Tell every follower that the requests of one host changed. */
  publish(hostId: string): void {
    this.write(`${JSON.stringify({ host: hostId })}\n`);
  }

  /** Follow the changes on a response that stays open until its client closes it or the feed is closed. */
  follow(request: http.IncomingMessage, response: http.ServerResponse): void {
    response.writeHead(200, { 'Content-Type': 'application/x-ndjson; charset=utf-8' });
    // The headers are what tells the client it is following, before any change there is to tell of.
    response.flushHeaders();
    this.followers.add(response);
    this.quietLineTimer ??= setInterval(() => {
      this.write('\n');
    }, this.quietLineIntervalMilliseconds).unref();
    request.once('close', () => {
      this.followers.delete(response);
      if (this.followers.size === 0) {
        this.stopQuietLines();
      }
      if (!response.writableEnded) {
        response.end();
      }
    });
  }

  /** End every stream, so that a doorway that stops is not held open by one. */
  close(): void {
    this.stopQuietLines();
    for (const follower of [...this.followers]) {
      this.followers.delete(follower);
      follower.end();
    }
  }

  private write(line: string): void {
    for (const follower of this.followers) {
      follower.write(line);
    }
  }

  private stopQuietLines(): void {
    if (this.quietLineTimer !== null) {
      clearInterval(this.quietLineTimer);
      this.quietLineTimer = null;
    }
  }
}

/** The owner route of the stream of changes, which is the computer's backend's alone to follow. */
export function createRequestsFollowRoute(feed: RequestChangeFeed): OwnerRoute {
  return (request, response, pathname) => {
    if (pathname !== REQUESTS_FOLLOW_PATH) {
      return Promise.resolve(false);
    }
    if (request.method !== 'GET') {
      sendOwnerError(response, 405, 'METHOD_NOT_ALLOWED', 'The changes to requests are followed with GET.');
    } else {
      feed.follow(request, response);
    }
    return Promise.resolve(true);
  };
}
