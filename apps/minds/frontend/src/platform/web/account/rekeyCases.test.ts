// The request that changes an account's data key against rekey-cases.json,
// the cases the desktop's backend runs through its own builder
// (imbue/minds/desktop_client/rekey_cases_test.py). The file is read as it
// is, with nothing here naming a case.

import { describe, expect, it } from "vitest";
import casesDocument from "../../../../rekey-cases.json";
import {
  buildRekeyRequest,
  findRemovalBlockers,
  hasSealedBlobKeys,
  REKEY_REBUILD_LIMIT,
} from "./rekey";
import type { RekeyRequest, SealedBlobs } from "./rekey";
import { aeadDecrypt, base64ToBytes, keyCheckOf } from "./secretbox";
import type { KeyBundle } from "./secretbox";

interface ExpectedRequest {
  expected_wrapped_dek: string | null;
  bundle: KeyBundle | null;
  records: unknown[];
  documents: unknown[];
  sealing_key_check: string | null | undefined;
}

interface RekeyCase {
  name: string;
  held_key_b64: string;
  default_key_b64: string | null;
  new_key_b64: string;
  expected_wrapped_dek: string | null;
  bundle: KeyBundle | null;
  listing: SealedBlobs;
  removal_blockers: {
    records: { workspace_id: string }[];
    documents: { kind: string; doc_id: string }[];
  };
  expect: { request: ExpectedRequest | null };
}

interface CasesDocument {
  rebuild_limit: number;
  cases: RekeyCase[];
}

const CASES = casesDocument as unknown as CasesDocument;
const SENT_CASES = CASES.cases.filter(
  (rekeyCase) => rekeyCase.expect.request !== null,
);
const BLOCKED_CASES = CASES.cases.filter(
  (rekeyCase) => rekeyCase.expect.request === null,
);
const textDecoder = new TextDecoder();

/** The keys a client tries on the part of an Imbue Cloud record, in order. */
function openingKeysOf(rekeyCase: RekeyCase): Uint8Array[] {
  return [
    base64ToBytes(rekeyCase.held_key_b64),
    ...(rekeyCase.default_key_b64 === null
      ? []
      : [base64ToBytes(rekeyCase.default_key_b64)]),
  ];
}

function builtRequest(rekeyCase: RekeyCase): Promise<RekeyRequest> {
  return buildRekeyRequest(
    rekeyCase.listing,
    {
      heldKey: base64ToBytes(rekeyCase.held_key_b64),
      defaultKey:
        rekeyCase.default_key_b64 === null
          ? null
          : base64ToBytes(rekeyCase.default_key_b64),
      newKey: base64ToBytes(rekeyCase.new_key_b64),
    },
    rekeyCase.expected_wrapped_dek,
    rekeyCase.bundle,
  );
}

async function plaintextOf(
  encodedBlob: string | null,
  key: Uint8Array,
): Promise<string | null> {
  return encodedBlob === null
    ? null
    : textDecoder.decode(await aeadDecrypt(key, base64ToBytes(encodedBlob)));
}

/** A built request in the shape a case expects it: each new blob as the text
 * it decrypts to under the new key. */
async function requestWithPlaintexts(
  request: RekeyRequest,
  newKey: Uint8Array,
): Promise<ExpectedRequest> {
  return {
    expected_wrapped_dek: request.expected_wrapped_dek,
    bundle: request.bundle,
    records: await Promise.all(
      request.records.map(async (entry) => ({
        workspace_id: entry.workspace_id,
        revision: entry.revision,
        plaintext: await plaintextOf(entry.encrypted_secrets, newKey),
      })),
    ),
    documents: await Promise.all(
      request.documents.map(async (entry) => ({
        kind: entry.kind,
        doc_id: entry.doc_id,
        revision: entry.revision,
        plaintext: await plaintextOf(entry.encrypted_payload, newKey),
      })),
    ),
    sealing_key_check: request.sealing_key_check,
  };
}

describe("the shared cases of the rekey", () => {
  it("were written for the rebuild limit this build has", () => {
    expect(CASES.rebuild_limit).toBe(REKEY_REBUILD_LIMIT);
  });

  it.each(CASES.cases)(
    "names what stands in the way of a removal: $name",
    async (rekeyCase) => {
      const blockers = await findRemovalBlockers(
        rekeyCase.listing,
        openingKeysOf(rekeyCase),
      );

      expect({
        records: blockers.workspaceIds.map((workspaceId) => ({
          workspace_id: workspaceId,
        })),
        documents: blockers.documents.map((document) => ({
          kind: document.kind,
          doc_id: document.docId,
        })),
      }).toStrictEqual(rekeyCase.removal_blockers);
    },
  );

  it.each(SENT_CASES)("builds the request: $name", async (rekeyCase) => {
    const request = await builtRequest(rekeyCase);

    expect(
      await requestWithPlaintexts(
        request,
        base64ToBytes(rekeyCase.new_key_b64),
      ),
    ).toStrictEqual(rekeyCase.expect.request);
  });

  it.each(BLOCKED_CASES)(
    "expects no request only of a removal that something stands in the way of: $name",
    async (rekeyCase) => {
      expect(rekeyCase.bundle).toBeNull();
      expect(
        hasSealedBlobKeys(
          await findRemovalBlockers(
            rekeyCase.listing,
            openingKeysOf(rekeyCase),
          ),
        ),
      ).toBe(true);
    },
  );
});

describe("a rekey request", () => {
  it("carries the four members the connector requires and the key it names, and of each row what names it, its revision and its blob", async () => {
    for (const rekeyCase of SENT_CASES) {
      const request = await builtRequest(rekeyCase);

      expect(Object.keys(request).sort()).toEqual([
        "bundle",
        "documents",
        "expected_wrapped_dek",
        "records",
        "sealing_key_check",
      ]);
      for (const entry of request.records)
        expect(Object.keys(entry).sort()).toEqual([
          "encrypted_secrets",
          "revision",
          "workspace_id",
        ]);
      for (const entry of request.documents)
        expect(Object.keys(entry).sort()).toEqual([
          "doc_id",
          "encrypted_payload",
          "kind",
          "revision",
        ]);
    }
  });

  it("names the key the account is left with: the one its bundle wraps, by the value the bundle carries, or the default key of a removal", async () => {
    for (const rekeyCase of SENT_CASES) {
      const request = await builtRequest(rekeyCase);

      expect(request.sealing_key_check).toBe(
        await keyCheckOf(base64ToBytes(rekeyCase.new_key_b64)),
      );
      if (rekeyCase.bundle !== null)
        expect(request.sealing_key_check).toBe(rekeyCase.bundle.key_check);
      else expect(rekeyCase.new_key_b64).toBe(rekeyCase.default_key_b64);
    }
  });

  it("seals every blob again, and never sends one as it was listed", async () => {
    for (const rekeyCase of SENT_CASES) {
      const listed = new Set(
        rekeyCase.listing.records.map((record) => record.encrypted_secrets),
      );

      const request = await builtRequest(rekeyCase);

      expect(
        request.records.filter(
          (entry) =>
            entry.encrypted_secrets !== null &&
            listed.has(entry.encrypted_secrets),
        ),
      ).toEqual([]);
    }
  });

  it("leaves a listed blob that is not base64 as stored", async () => {
    const rekeyCase = SENT_CASES.find(
      (each) => each.listing.records.length > 0,
    );
    if (rekeyCase === undefined) throw new Error("no case lists a record");
    const [first] = rekeyCase.listing.records;

    const request = await builtRequest({
      ...rekeyCase,
      listing: {
        ...rekeyCase.listing,
        records: [{ ...first, encrypted_secrets: "not base64 at all" }],
      },
    });

    expect(request.records).toEqual([
      {
        workspace_id: first.workspace_id,
        revision: first.revision,
        encrypted_secrets: null,
      },
    ]);
  });
});
