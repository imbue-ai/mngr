import { describe, expect, it } from "vitest";
import casesDocument from "../../../own-storage-env-cases.json";
import {
  holdsOwnStorageCredentials,
  isOwnStorageEnv,
  parseResticEnv,
  repositoryOfEnv,
} from "./resticEnv";

describe("parseResticEnv", () => {
  it("handles export, quotes and comments", () => {
    const parsed = parseResticEnv(
      "# header\nexport RESTIC_REPOSITORY=s3:r\nAWS_ACCESS_KEY_ID=\"a b\"\n\n# c\nRESTIC_PASSWORD='p'\n",
    );

    expect(Object.fromEntries(parsed)).toEqual({
      RESTIC_REPOSITORY: "s3:r",
      AWS_ACCESS_KEY_ID: "a b",
      RESTIC_PASSWORD: "p",
    });
  });

  it("skips lines with no key, and keeps everything after the first equals sign", () => {
    const parsed = parseResticEnv(
      'no equals here\n=value\nTOKEN=a=b=c\nUNMATCHED="open\n',
    );

    expect(Object.fromEntries(parsed)).toEqual({
      TOKEN: "a=b=c",
      UNMATCHED: '"open',
    });
  });
});

// Each answer below is what `repository_of_env` in the desktop's backend
// (imbue/minds/desktop_client/backup_env_store.py) gives for the same text.
describe("repositoryOfEnv", () => {
  it.each([
    [
      "RESTIC_REPOSITORY=rest:https://b.example/u/a/\n",
      "rest:https://b.example/u/a",
    ],
    [
      "export  RESTIC_REPOSITORY = 'rest:https://b.example/u/a//' \n",
      "rest:https://b.example/u/a",
    ],
    ['RESTIC_REPOSITORY=" s3:r/ "\n', "s3:r"],
    ["RESTIC_PASSWORD=p\n", ""],
    ["RESTIC_REPOSITORY=one\rRESTIC_REPOSITORY=two\u2028", "two"],
  ])("reads %j as the repository %j", (envText, repository) => {
    expect(repositoryOfEnv(envText)).toBe(repository);
  });

  it("ends a line and trims a blank where Python does, and nowhere else", () => {
    // Python ends a line at U+0085 and U+001C, which JavaScript does not.
    expect(repositoryOfEnv("A=1\u0085RESTIC_REPOSITORY=s3:x\u001cB=2")).toBe(
      "s3:x",
    );
    // Python trims U+001F, which JavaScript does not.
    expect(repositoryOfEnv("RESTIC_REPOSITORY=s3:a\u001f\n")).toBe("s3:a");
    // JavaScript trims a byte order mark, which Python keeps as part of the key.
    expect(repositoryOfEnv("\ufeffRESTIC_REPOSITORY=s3:bom\n")).toBe("");
  });
});

// The cases the desktop's backend runs through its own judgment
// (imbue/minds/desktop_client/own_storage_env_cases_test.py). The file is
// read as it is, with nothing here naming a case.
describe("isOwnStorageEnv", () => {
  it.each(casesDocument.cases)(
    "judges the env of its shared case: $name",
    (ownStorageCase) => {
      expect(isOwnStorageEnv(ownStorageCase.env)).toBe(
        ownStorageCase.is_own_storage,
      );
    },
  );
});

describe("holdsOwnStorageCredentials", () => {
  const imbueCloudEnv =
    casesDocument.cases.find((each) => !each.is_own_storage)?.env ?? "";
  const ownStorageEnv =
    casesDocument.cases.find((each) => each.is_own_storage)?.env ?? "";

  it("is true when any env in use or kept is for storage of the user's own", () => {
    expect(holdsOwnStorageCredentials(ownStorageEnv, [])).toBe(true);
    expect(holdsOwnStorageCredentials(imbueCloudEnv, [ownStorageEnv])).toBe(
      true,
    );
    expect(holdsOwnStorageCredentials(null, [ownStorageEnv])).toBe(true);
  });

  it("is false for a workspace that holds none, and for one that holds only Imbue Cloud's", () => {
    expect(holdsOwnStorageCredentials(null, [])).toBe(false);
    expect(holdsOwnStorageCredentials(imbueCloudEnv, [imbueCloudEnv])).toBe(
      false,
    );
  });
});
