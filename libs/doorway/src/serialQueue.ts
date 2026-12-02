/**
 * Runs tasks one at a time, in the order they were handed over. A task that
 * fails fails for whoever handed it over, and the next one runs all the same.
 */
export class SerialQueue {
  private tail: Promise<unknown> = Promise.resolve();

  run<T>(task: () => Promise<T>): Promise<T> {
    const turn = this.tail.then(task);
    this.tail = turn.catch(() => undefined);
    return turn;
  }
}
