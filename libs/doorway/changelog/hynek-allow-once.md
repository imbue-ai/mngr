- A new owner operation, `requests/grant-limited`, grants a permission request for a third-party service for a number of requests. It takes `{"request_id", "grant", "use_limit"}`, gives the request the verdict `GRANTED`, and keeps the grant beside the policy (`limited_grants.json`) without changing the policy's rules. The signed listener carries it, and a doorway names it in its status as `requests.grant-limited`.

- The gateway looks at those grants only for a request its caller's policy refused. A request one of a grant's chosen permissions covers is let through and takes one of its uses, a request the scope's implicit permissions cover is let through without taking one, whether or not a chosen permission covers it too, and a grant with no use left is removed. A use is taken before the request is sent, so a failed request and a dry run each take one.

- The snapshot answers these grants as `limited_grants`, each with the uses it has left, apart from the policy's own `grants`. `policy/revoke` and `credentials/clear` remove an account's grants of this kind with its others.

- The doorway depends on `@imbue-ai/detent` directly, pinned to the version latchkey ships, to read such a grant the way a policy's rule is read.
