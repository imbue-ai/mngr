/** Base of every error the doorway raises for itself. */
export class DoorwayError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
  }
}

/** The configuration the doorway was started with cannot be used. */
export class ConfigurationError extends DoorwayError {}

/** A document cannot be read, or one of its entries cannot be applied. Its message is what the sender is told. */
export class DocumentError extends DoorwayError {}

/** A file of the machine cannot be read or written as the doorway needs. */
export class MachineFileError extends DoorwayError {}

/** What a caught value says of itself: an error's message, and anything else as text. */
export function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
