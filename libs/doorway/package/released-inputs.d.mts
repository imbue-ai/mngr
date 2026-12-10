export declare const RELEASED_INPUTS_FILENAME: string;

export declare function releaseInputsDigest(projectDirectory: string): string;

export declare function readDoorwayVersion(projectDirectory: string): string;

export declare function parseReleasedInputs(text: string): Map<string, string>;

export declare function readReleasedInputs(projectDirectory: string): Map<string, string>;

export declare function describeUnraisedVersion(checkout: {
  readonly version: string;
  readonly digest: string;
  readonly releasedInputs: ReadonlyMap<string, string>;
}): string | null;
