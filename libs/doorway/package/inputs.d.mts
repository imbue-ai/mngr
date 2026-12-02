export declare const PACKAGE_INPUT_PATHS: readonly string[];
export declare const INPUTS_DIGEST_FILENAME: string;

export declare function packageInputsDigest(projectDirectory: string, architectures: readonly string[]): string;

export declare function recordPackageInputs(outputDirectory: string, digest: string): void;

export declare function isBuiltPackageCurrent(built: {
  readonly distDirectory: string;
  readonly outputDirectory: string;
  readonly architectures: readonly string[];
  readonly digest: string;
}): boolean;
