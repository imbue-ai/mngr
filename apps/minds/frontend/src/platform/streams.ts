// The stream a server pushes events over, as the code that reads one sees it.

export interface EventSourceLike {
  close(): void;
  onmessage: ((event: { data: string }) => void) | null;
  onerror: ((event: unknown) => void) | null;
}
