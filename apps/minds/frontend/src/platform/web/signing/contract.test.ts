// The signed path's contract as this front end holds it, against the
// doorway's own (libs/doorway/src/signed/types.ts): a path, a content type, a
// label or a refusal that one side changed fails here.

import { describe, expect, it } from "vitest";
import {
  constantOfDoorwaySource,
  listOfDoorwaySource,
  numbersOfDoorwayRecord,
  templateFunctionOfDoorwaySource,
  wordsOfDoorwayType,
} from "../../machine/doorwaySource.testing";
import { OPERATION_NAMES, operationPath } from "../../machine/operations";
import { DOORWAY_OWNER_PREFIX } from "../../machine/sender";
import * as contract from "./contract";
import { CREATED_WINDOW_SECONDS } from "./profile";

const SOURCE = "signed/types.ts";

const TEXT_CONSTANTS = [
  "SIGNED_KEY_PATH",
  "SIGNED_ENVELOPE_PATH",
  "KEY_CONTENT_TYPE",
  "ENVELOPE_CONTENT_TYPE",
  "REFUSAL_CONTENT_TYPE",
  "HPKE_SUITE_NAME",
  "HPKE_REQUEST_INFO_LABEL",
  "HPKE_RESPONSE_EXPORT_LABEL",
  "RESPONSE_KEY_INFO",
  "RESPONSE_NONCE_INFO",
] as const;

const NUMBER_CONSTANTS = [
  "RESPONSE_NONCE_BYTES",
  "PADDING_LENGTH_PREFIX_BYTES",
  "PADDING_FIRST_SIZE_BYTES",
  "PADDING_STEP_BYTES",
  "SIGNED_BODY_LIMIT_BYTES",
  "SIGNED_LARGE_BODY_LIMIT_BYTES",
] as const;

describe("the signed path's contract", () => {
  it.each(TEXT_CONSTANTS)("gives %s the doorway's value", (name) => {
    expect(contract[name]).toBe(constantOfDoorwaySource(SOURCE, name));
  });

  it.each(NUMBER_CONSTANTS)("gives %s the doorway's value", (name) => {
    expect(String(contract[name])).toBe(constantOfDoorwaySource(SOURCE, name));
  });

  it("gives a request the lifetime the doorway's verifier holds one to", () => {
    expect(String(CREATED_WINDOW_SECONDS)).toBe(
      constantOfDoorwaySource("signed/profile.ts", "REQUEST_WINDOW_SECONDS"),
    );
  });

  it("names the audience of a host as the doorway does", () => {
    const doorwaysAudienceOf = templateFunctionOfDoorwaySource(SOURCE, "audienceOf");

    expect(contract.audienceOf("host-0d0e")).toBe(doorwaysAudienceOf("host-0d0e"));
    expect(doorwaysAudienceOf("host-0d0e")).toContain("host-0d0e");
  });

  it("names the operations the signed listener carries", () => {
    expect([...contract.SIGNED_OPERATION_PATHS]).toEqual(
      listOfDoorwaySource(SOURCE, "SIGNED_OPERATION_PATHS"),
    );
  });

  it("names every refusal outside the envelope, with its status", () => {
    expect([...contract.SIGNED_REFUSAL_CODES]).toEqual(
      wordsOfDoorwayType(SOURCE, "SignedRefusalCode"),
    );
    expect(contract.SIGNED_REFUSAL_STATUS).toEqual(
      numbersOfDoorwayRecord(SOURCE, "SIGNED_REFUSAL_STATUS"),
    );
  });

  it("names every step of the verifier that refuses a signature", () => {
    expect([...contract.SIGNATURE_REFUSAL_DETAILS]).toEqual(
      wordsOfDoorwayType(SOURCE, "SignatureRefusalDetail"),
    );
  });

  it("is carried every operation this front end sends, and the status", () => {
    const carried = new Set<string>(contract.SIGNED_OPERATION_PATHS);
    for (const operation of OPERATION_NAMES)
      expect(carried).toContain(
        `${DOORWAY_OWNER_PREFIX}/${operationPath(operation)}`,
      );
    expect(carried).toContain(`${DOORWAY_OWNER_PREFIX}/status`);
  });
});
