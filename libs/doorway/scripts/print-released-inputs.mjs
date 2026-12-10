// Print the line that records this checkout as a release in
// released-inputs.json: the version in package.json, and the digest of
// everything a release build of this checkout reads.
import { readDoorwayVersion, releaseInputsDigest } from '../package/released-inputs.mjs';
import { PROJECT_DIRECTORY } from './dist-directories.mjs';

const version = readDoorwayVersion(PROJECT_DIRECTORY);
process.stdout.write(`${JSON.stringify(version)}: ${JSON.stringify(releaseInputsDigest(PROJECT_DIRECTORY))}\n`);
