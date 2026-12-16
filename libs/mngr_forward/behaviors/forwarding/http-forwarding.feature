Feature: HTTP byte-forwarding
  An authenticated request to a routable agent origin is passed through to that agent's backend, and the backend's answer is passed back, with as little interpretation as possible.
  The proxy adds behavior only at the security boundary and when no backend answer exists.

  Background:
    Given a running forward proxy
    And a signed-in user
    And a known agent whose backend is routable

  @request-preserved
  Scenario: The request reaches the backend as sent
    When the user's client sends a request to the agent origin
    Then the backend receives the same method, path, query string, and body
    And the Host header names the backend rather than the agent origin
    And the proxy's session cookie is not among the forwarded cookies

  @request-headers-stamped
  Scenario: The proxy stamps the host application's per-agent headers on every forwarded request
    An embedding host application may hand the proxy a request-headers file naming, per agent or for every agent, headers to set on the requests it forwards.
    Every header the file names anywhere is dropped from the inbound request before the agent's own values are set, so a backend page cannot forge one; headers the file does not name pass through untouched.

    Given a request-headers file that names headers for the agent
    When the user's client sends a request to the agent origin carrying its own copy of one of those headers
    Then the backend receives the headers the file prescribes for the agent
    And the client's copy of the named header was replaced, not passed through

  @response-preserved
  Scenario: A backend answer returns to the client unchanged
    The status, the headers, and the body bytes pass back as the backend sent them, duplicate headers included, so a declared length and a content encoding describe exactly the bytes the client receives.
    Only the transfer framing is the proxy's own.
    This fidelity is for every answer that is not an event stream; on an event stream the proxy owns the response framing, so a stream's headers do not pass through unchanged (see `sse-streamed`).

    When the backend answers a forwarded request that is not an event stream
    Then the client receives the backend's status code, its headers other than the transfer framing, and its body bytes unchanged

  @head-length-preserved
  Scenario: A HEAD answer declares the length the backend declared
    A HEAD answer has no body, so its length is the backend's account of the body a GET would carry, and the proxy passes that on rather than deriving a length from the empty body.

    When the client sends HEAD for a resource the backend answers with a declared length
    Then the client's response declares the length the backend declared
    And a GET of the same resource declares that same length

  @response-relayed
  Scenario: A long answer reaches the client as it arrives
    The proxy holds a backend's body in a buffer of fixed size before the client receives anything, and sends a body that fits the buffer whole.
    A body that outgrows the buffer, or whose declared length is longer than the buffer, is relayed as it arrives from then on, so a long download costs the proxy no more than the buffer and starts reaching the client before the backend has sent all of it.

    When the backend answers with a body longer than the proxy's buffer
    Then the client receives the first part of the body before the backend has sent the rest

  @encodings-as-accepted
  Scenario: The backend is offered only the content encodings the client accepts
    The proxy relays the backend's bytes as encoded, so it adds no accepted content encoding of its own to a forwarded request.

    When the user's client sends a request that names no accepted content encoding
    Then the forwarded request names no accepted content encoding either

  @frame-ancestors-appended
  Scenario: The proxy appends its own framing policy to every agent response
    Embedding policy is the proxy's to set, so it appends a frame-ancestors content-security-policy to each agent response rather than altering what the backend sent; multiple such headers compose by intersection.

    When the backend answers a forwarded request
    Then the client's response carries the backend's own headers plus the proxy's appended frame-ancestors policy

  @default-service-origin-isolated
  Scenario: A host application can have the default service's origins ask for a process of their own
    A default service that frames the agent's other services shares a browser process with them unless its origin asks otherwise, and a browser decides that from the first document it loads on an origin.
    Asked to, the proxy therefore adds "Origin-Agent-Cluster: ?1" to every response on an origin the default service is served on, and to no response on the agent's other service origins.
    A backend that sets that header itself keeps its own value.

    Given the proxy was started with default-service origin isolation
    When the backend answers a forwarded request on the default service's origin
    Then the client's response carries "Origin-Agent-Cluster: ?1"
    And a response on another service's origin of the same agent does not carry that header

  @redirects-not-followed
  Scenario: Backend redirects go to the client, not the proxy
    When the backend answers with a redirect
    Then the client receives that redirect itself
    And the proxy does not follow it

  @sse-streamed
  Scenario: Event streams flow incrementally
    When the user's client requests an event stream
    Then bytes from the backend are delivered to the client as they arrive
    And the proxy does not wait for the response to complete

  @errors-pass-through
  Rule: A backend's own response is never reinterpreted
    A non-success status the backend produces is the backend's answer, and the proxy forwards it unchanged.
    The proxy's own error responses occur only when no backend answer exists.

    @backend-error-forwarded
    Example: A backend error page reaches the client as the backend produced it
      When the backend answers a forwarded request with an error status and a body of its own
      Then the client receives exactly that status and body
