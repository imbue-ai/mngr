export interface Logger {
  readonly info: (message: string) => void;
  readonly warning: (message: string) => void;
  readonly error: (message: string) => void;
}

type LogLevel = 'INFO' | 'WARNING' | 'ERROR';

function formatLine(level: LogLevel, message: string): string {
  return `${new Date().toISOString()} ${level} ${message}\n`;
}

/** One line for each event on the stream given, which is the process's standard error outside tests. */
export function createStreamLogger(stream: NodeJS.WritableStream): Logger {
  return {
    info: (message) => stream.write(formatLine('INFO', message)),
    warning: (message) => stream.write(formatLine('WARNING', message)),
    error: (message) => stream.write(formatLine('ERROR', message)),
  };
}
