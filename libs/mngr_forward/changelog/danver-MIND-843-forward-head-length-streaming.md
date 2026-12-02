`mngr forward` now passes a backend's answer back as the backend sent it, and relays a long answer as it arrives instead of reading the whole of it first.

- A `HEAD` request reports the length the backend declared. Before, the proxy rebuilt every answer from the body it had read, so every `HEAD` reported `Content-Length: 0`, and Imbue Studio's Files app showed "0 bytes" for a file the first time it was opened.

- The body reaches the client byte for byte, in the backend's own content encoding, with the backend's `Content-Length` and `Content-Encoding`. Before, the proxy decoded the body and re-derived both headers. The proxy no longer adds an `Accept-Encoding` of its own to a request whose client sent none.

- The proxy holds at most 1 MiB of a body. A longer body, or one whose declared length is longer, is relayed as it arrives, so a large download or a video no longer costs its full size in the proxy's memory and starts arriving before the backend has finished sending it. If the backend is lost partway through a relay, the client's transfer is cut short and the same backend-failure envelope is emitted; an answer lost before the relay began still gets a 502.

- The advisory `STALLED` envelope is cancelled once the backend's response headers arrive, so a slow download no longer reports its backend as stalled.

- Over HTTP/2 the proxy cuts a relay short by resetting just its stream (`RST_STREAM` with `INTERNAL_ERROR`, which Chromium reports as `net::ERR_HTTP2_PROTOCOL_ERROR`), so the client sees the transfer fail at once while the connection's other streams carry on. Any response the proxy leaves unfinished over HTTP/2 is now reset the same way, including a streamed response abandoned because its client stopped reading; before, such a stream stayed open, and held its buffer on the server, for as long as its connection did.

The `async`/`await` and `asyncio`-import ratchets in `test_ratchets.py` rise from 126 to 157 and from 4 to 5. The relay and the stream reset run inside the ASGI server, which needs async code, and the reset's unit test has to run a coroutine.
