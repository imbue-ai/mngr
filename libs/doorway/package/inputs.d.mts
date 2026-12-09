export declare const PACKAGE_INPUT_PATHS: readonly string[];
export declare const INPUTS_DIGEST_FILENAME: string;

export declare function packageInputsDigest(projectDirectory: string, architectures: readonly string[]): string;

export declare const PROGRAM_INPUTS_DIGEST_FILENAME: string;

export declare function recordProgramInputs(distDirectory: string, digest: string): void;

export declare function isBuiltProgramCurrent(built: {
  readonly distDirectory: string;
  readonly digest: string;
}): boolean;

export declare function recordPackageInputs(outputDirectory: string, digest: string): void;

export declare function isBuiltPackageCurrent(built: {
  readonly distDirectory: string;
  readonly outputDirectory: string;
  readonly architectures: readonly string[];
  readonly digest: string;
}): boolean;
