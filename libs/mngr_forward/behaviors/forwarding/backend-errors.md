# Backend errors: timing and the stdout side channel

## What the client observes versus what the timing is

The scenarios in `backend-errors.feature` state only the status a requesting client observes.
Three timing facts sit behind them and are easy to misread.

The proxy does not cap a request's total duration: a backend that keeps answering, however slowly, is never cut off, because a cap there would break any agent endpoint that legitimately runs long.
What bounds a silent backend is a per-read timeout on the gap between bytes, not a whole-request deadline; a request whose backend accepts and then goes silent trips that timeout and resolves to the 504 in `wedged-backend-504`, and a relay whose backend goes silent partway is cut short as in `relayed-response-loss`.

Separately, and without touching the request, a backend that has not sent its response headers for a request that is not an event stream within a short window causes the proxy to emit an advisory "STALLED" event on its stdout stream.
That event only enrolls the agent for active probing; it never abandons the request.
A backend that has sent its headers has answered, so a body that takes long to arrive raises no such event.

How a relay is cut short depends on the protocol it is carried over, and the client sees it at once either way.
Over HTTP/1.1 the connection closes short of the declared length, or without the final chunk of a body with no declared length.
Over HTTP/2 the proxy resets that one stream with the error code `INTERNAL_ERROR`, and the connection's other streams carry on.

## The stdout side channel

Backend failures also surface as machine-readable events on the proxy's stdout stream, which an embedding consumer drives its recovery from rather than the HTTP responses its users never see directly.
That stream decomposes a failure -- a connect error, an exhausted pool, a backend that listens but never answers -- into reasons a consumer can act on, where the HTTP status only says retry, lost, or timed out.
The proxy's own answers also name their case to the requesting client, in the `X-Mngr-Forward-Reason` header (`unavailable-reason`), but only the stream reaches a consumer that did not make the request.

That stdout contract is deliberately left unspecified in this corpus for now; it belongs to a planned stream area covering the whole envelope stream.
Until that area lands, the payload shapes in `imbue/mngr_forward/data_types.py` are the reference for the stream.
