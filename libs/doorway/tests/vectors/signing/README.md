# Cases for the signed path

The cases here hold the doorway's signed listener and the web client's sender to one behaviour.
The doorway's tests read them from this directory, and so do the front end's (`apps/minds/frontend/src/platform/web/`).

## `owner_exec_vectors.json`

The cases of the signature profile (`docs/signature_profile.md`), copied from the repository `imbue-ai/owner-exec`.
It holds signed requests, signed answers and the closing signatures of streams, each with whether a verifier accepts it.
A verifier is run on every case, and a signer's output is checked with the rules the cases exercise.
Nothing regenerates this file.

## `envelope.json`

The cases of the encrypted envelope (`src/signed/types.ts`, and section 4.3 of `specs/web-desktop-consolidation/phase_9_signed_path.md`).
The file is `{ "description": "...", "padding": [ ... ], "cases": [ ... ] }`.

`padding` holds how large the padded form of some number of bytes is, as `{ "length", "padded_length" }`: for no bytes, on each side of 1 KiB, 32 KiB and 64 KiB, which are sizes the doubling reaches, and above 64 KiB, where a size is the next multiple of 64 KiB.
Both implementations pad that many bytes and are held to the size.
It is written by hand.

Each case of `cases` fixes every random value, so that both implementations produce the same bytes:

```json
{
  "name": "a grant",
  "audience": "vm:host-0d0e5d8344bc4b019948c3c6266c573e",
  "signer_key_id": "SHA256:...",
  "machine_private_key": "<base64 of the 32 bytes of the machine's X25519 private key>",
  "machine_public_key": "<base64 of its 32 bytes>",
  "key_id": "<16 hex characters>",
  "sender_ephemeral_key_material": "<base64 of the 32 bytes HPKE's sender derives its ephemeral key from>",
  "inner_request": { "method": "POST", "path": "/doorway/v1/policy/grant", "body": { } },
  "padded_request": "<base64>",
  "envelope": { "key_id": "...", "enc": "<base64>", "ciphertext": "<base64>" },
  "response_nonce": "<base64 of 32 bytes>",
  "inner_answer": { "status": 200, "body": { } },
  "padded_answer": "<base64>",
  "answer": { "nonce": "<base64>", "ciphertext": "<base64>" }
}
```

- Every base64 is the standard alphabet with its padding.
- The plaintext of a request is the UTF-8 of `JSON.stringify({ method, path, body })`, with the members in that order, and of an answer `JSON.stringify({ status, body })`.
  The members of a `body` are in the order the case has them.
- `sender_ephemeral_key_material` is what RFC 9180 calls `ikmE`: the sender's ephemeral key is `DeriveKeyPair` of it, which the `hpke-js` packages take as `ekm`.
- An answer's `ciphertext` is what AES-256-GCM gives followed by its 16-byte tag, as WebCrypto returns the two.

One case holds a request above 64 KiB, which is padded to twice that.
A request above 128 KiB, the first whose size doubling would not give, would make the file larger than a file of this repository may be, so `padding` holds those sizes and no case does.

The doorway's test (`tests/signedEnvelope.test.ts`) writes `machine_public_key`, `key_id`, `padded_request`, `envelope`, `padded_answer` and `answer` when it is run with `UPDATE_SIGNING_VECTORS=1`, from the other members, and otherwise checks them.
The front end's test reads the file and checks that its own code seals each `inner_request` to the same `envelope` and opens each `answer` to the same `inner_answer`.
