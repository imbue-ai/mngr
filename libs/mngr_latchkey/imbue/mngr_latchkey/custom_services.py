"""User-created custom services: their naming rule, and the shape of their config entries.

A *custom service* is one an agent asked for at runtime, rather than one this
package ships. It exists as a single entry in latchkey's own ``config.json``, under
``registeredServices``, keyed by a name this module derives from the domain.
There is no second file: everything else about such a service -- its label, the
Detent scope it exposes, the domain that scope pins -- follows from that entry,
so a parallel store could only ever be a copy free to disagree with the file
that actually drives the gateway.

That makes this module pure derivation, in two directions that never meet:

* **Creating one.** :func:`custom_service_name` and
  :func:`build_custom_service_registration` turn a validated domain (plus an
  optional browser sign-in, described as ``latchkey services register`` takes
  it, or the header a pasted token is sent as, kept under a key of our own that
  latchkey preserves) into the name and the ``registeredServices`` value the
  desktop merges into ``config.json``.
* **Reading them back.** :func:`custom_service_catalog_payload` projects a
  ``registeredServices`` block into catalog entries in the shape
  ``services.json`` already uses, which is what
  :class:`~imbue.mngr_latchkey.services_catalog.ServicesCatalog` overlays and
  what ``core`` materializes for the gateway extensions.

Both directions take and return data, never a path: loading that block off disk
and writing it back both belong to ``core``.

The name is *never* parsed back into a domain. The domain is recovered from the
entry's ``baseApiUrl`` instead -- parsing a URL, which is what URLs are for --
so the naming rule only has to be injective, not reversible.

Bundled additional services (:mod:`imbue.mngr_latchkey.additional_services`,
currently just ``claude-ai``) are a separate mechanism and are untouched by
this one. They carry curated labels, brand marks and hand-written permission
schemas that a derived service has no way to express, and hosts in the field
hold rules naming their scopes, so they stay where they are. The two only meet
in the catalog, where this module's entries are overlaid on top of theirs.
"""

import re
from collections.abc import Mapping
from enum import StrEnum
from enum import auto
from typing import Final
from typing import assert_never
from urllib.parse import SplitResult
from urllib.parse import urlsplit

from loguru import logger
from pydantic import Field
from pydantic import JsonValue
from pydantic import StrictBool
from pydantic import ValidationError

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr_latchkey.baseline_permissions import GATEWAY_SELF_HOST

# Prefix marking a registration as one created here on an agent's behalf.
#
# It does two jobs. It keeps derived names clear of every service latchkey
# ships -- all of which are plain names like ``slack`` or ``google-gmail``,
# none carrying an underscore -- and of anything a user registered themselves
# with ``latchkey services register``. And it is how the catalog projection
# below recognizes its own entries, since latchkey's ``registeredServices``
# block is a flat namespace shared with those other two kinds.
#
# Latchkey's loader silently *skips* a registration whose name a builtin
# already holds, so were latchkey ever to ship a ``custom_``-prefixed service
# it would disable one of ours without erroring. ``core`` reports that case
# rather than leaving it silently dead.
CUSTOM_SERVICE_NAME_PREFIX: Final[str] = "custom_"

# What a domain may look like: dot-separated labels of ASCII letters, digits
# and hyphens. That is the alphabet a latchkey service name can carry once
# ``.`` is swapped for ``_`` (the name alphabet is ``[a-z0-9_-]``), and the
# swap is one-to-one only because ``_`` itself is excluded here. Nothing about
# public DNS is assumed beyond that: a single label, a private suffix, an IPv4
# address are all fine, since the dialog shows the user the exact origin they
# are approving. Non-ASCII names must arrive as their punycode form. Mirrored
# by ``CUSTOM_SERVICE_DOMAIN_PATTERN`` in the gateway extension.
DOMAIN_PATTERN: Final[str] = r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$"
_DOMAIN_RE: Final[re.Pattern[str]] = re.compile(DOMAIN_PATTERN)

# The DNS limit on a full name; longer is not a hostname anything will resolve.
MAX_DOMAIN_LENGTH: Final[int] = 253


class LoginFlow(StrEnum):
    """Latchkey's generic browser sign-in flows, named as ``latchkey services register --login-flow`` names them.

    Explicit values rather than derived ones: these are latchkey's own names
    and travel verbatim into ``config.json``.
    """

    COOKIE_CAPTURE = "cookie-capture"
    TOKEN_CAPTURE = "token-capture"
    MCP = "mcp"


def is_system_browser_login_flow(flow: LoginFlow) -> bool:
    """Whether a service registered with ``flow`` signs in through the user's own browser when asked to.

    What ``latchkey services info`` reports as the ``systemBrowserLogin``
    capability of a registered service, known ahead of the registration: the
    MCP flow's OAuth sign-in only needs a page opened and a callback caught,
    while cookie and token capture read what the browser ends up holding,
    which only the browser latchkey controls can give.
    """
    match flow:
        case LoginFlow.MCP:
            return True
        case LoginFlow.COOKIE_CAPTURE | LoginFlow.TOKEN_CAPTURE:
            return False
        case _:
            assert_never(flow)


class CookieCaptureParams(FrozenModel):
    """The ``--login-flow-params`` of ``cookie-capture``, keyed as latchkey keys them.

    Deserialized to reject anything latchkey would not understand, then the
    agent's original object is what gets registered.
    """

    cookie_keys: tuple[str, ...] = Field(alias="cookieKeys", description="Cookies to capture; at least one.")
    cookie_url: str | None = Field(
        default=None,
        alias="cookieUrl",
        description="URL the cookies must apply to; defaults to the login URL.",
    )


class TokenCaptureParams(FrozenModel):
    """The ``--login-flow-params`` of ``token-capture``, keyed as latchkey keys them."""

    token_url: str = Field(alias="tokenUrl", description="Endpoint whose JSON response carries the token.")
    token_field: str = Field(alias="tokenField", description="Where the token sits in that JSON, dotted if nested.")
    header: str | None = Field(
        default=None,
        description="Header to store the token as; must contain '{token}'. Defaults to a bearer Authorization header.",
    )


class McpParams(FrozenModel):
    """The ``--login-flow-params`` of ``mcp``, keyed as latchkey keys them.

    OAuth with dynamic client registration against an MCP server. The
    authorization endpoint is not among them: it is the page the browser opens,
    so it travels as the login URL, as it does for every flow.
    """

    mcp_endpoint: str = Field(alias="mcpEndpoint", description="URL that JSON-RPC messages are POSTed to.")
    token_endpoint: str = Field(alias="tokenEndpoint", description="The authorization server's OAuth token endpoint.")
    registration_endpoint: str = Field(
        alias="registrationEndpoint", description="The authorization server's dynamic client registration endpoint."
    )
    scopes: tuple[str, ...] | None = Field(default=None, description="Scopes to request; defaults to none.")
    issues_refresh_tokens: StrictBool | None = Field(
        default=None,
        alias="issuesRefreshTokens",
        description="False for a server that issues access tokens only; defaults to true.",
    )


TOKEN_PLACEHOLDER: Final[str] = "{token}"
# An RFC 7230 header-name token. Mirrored by ``HEADER_NAME_RE`` in the gateway
# extension.
HEADER_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
# The header a custom service sends a pasted token as when the request names none.
DEFAULT_CREDENTIAL_HEADER: Final[str] = "Authorization: Bearer {token}"
# Mirrored by ``MAX_CREDENTIAL_INSTRUCTIONS_LENGTH`` in the gateway extension.
MAX_CREDENTIAL_INSTRUCTIONS_LENGTH: Final[int] = 500
# Where a custom service's header lives on its ``registeredServices`` entry. A
# key of our own: latchkey preserves keys it does not know, and the merge that
# writes the block keeps every entry it does not own, so the header travels with
# the registration to every gateway that serves it.
CREDENTIAL_HEADER_REGISTRATION_KEY: Final[str] = "mindsCredentialHeader"
_HOST_HEADER_NAME: Final[str] = "host"
_GATEWAY_HEADER_PREFIX: Final[str] = "x-latchkey-"
# Every control character but HTAB, which the field-value grammar allows. A
# header line is one line: a CR or LF after the checked name would carry a
# second header behind it.
_HEADER_CONTROL_CHARACTER_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# What a browser's and latchkey's URL parser drops or rewrites as it reads: a backslash becomes a slash, and
# white space and control characters go. ``urlsplit`` keeps a backslash in the host, so a URL that holds one names
# another host here than where the request goes.
_URL_REWRITTEN_CHARACTER_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\\\s\x00-\x1f\x7f\ufeff]")
# A host a browser's and latchkey's URL parser reads as an IPv4 address: one whose last label is a number, decimal
# or hexadecimal. It reads ``3.4`` as 3.0.0.4, where ``urlsplit`` keeps the text.
_HOST_ENDING_IN_A_NUMBER_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?:^|\.)(?:[0-9]+|0x[0-9a-f]*)\Z")
# A path segment that a URL parser or a server resolves away: ``.`` or ``..``, with a dot written ``%2e`` and a
# separator written ``%2f`` or ``%5c`` counted too.
_RESOLVED_PATH_SEGMENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:^|/|%2f|%5c)(?:\.|%2e){1,2}(?:/|%2f|%5c|\Z)", re.IGNORECASE
)


class Scheme(LowerCaseStrEnum):
    """The schemes a custom service may be reached over.

    The request has to name one; ``http`` exists for services on private
    networks that have no certificate, and the dialog says out loud that
    credentials sent to one travel in the clear. Detent matches a scope on
    ``protocol`` as well as ``domain``, so the scheme is pinned by the grant,
    and the scheme is part of the service name, so an http and an https
    service on one domain are two services.
    """

    HTTPS = auto()
    HTTP = auto()


SCHEMES: Final[frozenset[str]] = frozenset(member.value for member in Scheme)


class CustomServiceError(ValueError):
    """Raised when a proposed custom service is not one we can register.

    A ``ValueError`` subclass (not a ``LatchkeyError``) so this module stays
    import-light: it is read by the catalog, which must not depend on ``core``.
    """


def validate_domain(raw_domain: str) -> str:
    """Return ``raw_domain`` lower-cased, or raise :class:`CustomServiceError`.

    Lower-casing is the one repair, since domains are case-insensitive and
    everything downstream -- the name, the scope's ``const``, the
    ``baseApiUrl`` -- has to agree on one spelling. Everything else is refused
    rather than fixed, stray whitespace included: the shape :data:`DOMAIN_PATTERN` describes, the DNS
    length limit, and the gateway's own address, which a custom service must
    never be because it would have credentials injected into requests to the
    gateway's own extension.
    """
    domain = raw_domain.lower()
    if not domain:
        raise CustomServiceError("A domain is required.")
    if len(domain) > MAX_DOMAIN_LENGTH:
        raise CustomServiceError(f"Domain is longer than {MAX_DOMAIN_LENGTH} characters: {raw_domain!r}.")
    if not _DOMAIN_RE.fullmatch(domain):
        raise CustomServiceError(
            f"Domain {raw_domain!r} is not a bare hostname: expected dot-separated labels of ASCII letters, "
            "digits and hyphens (no scheme, port, path, underscore or wildcard; non-ASCII names in punycode)."
        )
    if domain == GATEWAY_SELF_HOST:
        raise CustomServiceError(f"Domain {raw_domain!r} is the latchkey gateway's own address.")
    return domain


def custom_service_name(domain: str, scheme: str) -> str:
    """Return the latchkey service name for ``scheme`` and ``domain``.

    ``https`` + ``example.com`` -> ``custom_https_example_com``. Latchkey's name
    alphabet (``^[a-z0-9][a-z0-9_-]*$``) admits no ``.``, so some substitution is
    forced; it does admit ``_``, and :func:`validate_domain` rejects a domain
    containing one, so ``.`` -> ``_`` is one-to-one. The scheme goes in front,
    followed by ``_``: the two schemes are fixed strings neither of which is a
    prefix of the other plus ``_``, so the pair is recoverable and two
    services -- one per scheme -- can share a domain. Two (scheme, domain)
    pairs can never produce one name, which the obvious ``.`` -> ``-`` would
    not give us, since it maps both ``a-b.com`` and ``a.b.com`` to ``a-b-com``.

    Reversibility is deliberately *not* provided: nothing needs to turn a name
    back into a domain (see the module docstring), so only injectivity is
    promised and only injectivity is tested.
    """
    return f"{CUSTOM_SERVICE_NAME_PREFIX}{scheme}_{domain.replace('.', '_')}"


def is_custom_service_name(name: str) -> bool:
    """Whether ``name`` is one derived here, rather than a builtin or a user's own registration."""
    return name.startswith(CUSTOM_SERVICE_NAME_PREFIX)


def custom_service_label(domain: str, scheme: str) -> str:
    """Return the label a custom service carries everywhere it is named: its origin, ``https://example.com``.

    The origin rather than the bare domain, because an http and an https
    service on one domain are two services and have to be told apart in a
    list; and rather than anything the agent could supply, because the origin
    is the one string that cannot misdescribe what the connection reaches.
    """
    return f"{scheme}://{domain}"


def base_api_url_for_domain(domain: str, scheme: str) -> str:
    """Return the ``baseApiUrl`` a custom service registers for ``domain``.

    Always the bare origin. Latchkey selects a service by ``url.startsWith(baseApiUrl)``
    while detent matches the scope on ``domain``, which it derives as the URL's
    *hostname* -- so an origin is the only base URL for which the two describe
    the same set of requests. A port would narrow latchkey's matching while
    staying invisible to detent, and a path would inject credentials more
    narrowly than the scope grants.
    """
    return f"{scheme}://{domain}/"


def validate_scheme(raw_scheme: str) -> Scheme:
    """Return the scheme, or raise :class:`CustomServiceError` if it is not one a custom service may use."""
    scheme = raw_scheme.strip().lower()
    if scheme not in SCHEMES:
        raise CustomServiceError(f"scheme must be one of {sorted(SCHEMES)}, got {raw_scheme!r}")
    return Scheme(scheme)


def scheme_from_base_api_url(base_api_url: str) -> Scheme | None:
    """Return the scheme of ``base_api_url`` when it is one a custom service may use, else ``None``."""
    try:
        scheme = urlsplit(base_api_url).scheme.lower()
    except ValueError:
        return None
    return Scheme(scheme) if scheme in SCHEMES else None


def domain_from_base_api_url(base_api_url: str) -> str | None:
    """Return the hostname of ``base_api_url``, or ``None`` when it has none.

    The hostname specifically, because that is what detent compares against the
    scope's ``const``: a hand-edited entry that grew a port or a path still
    resolves to the domain the permission check will actually see.
    """
    try:
        hostname = urlsplit(base_api_url).hostname
    except ValueError:
        return None
    if hostname is None or not hostname:
        return None
    return hostname.lower()


def build_custom_service_scope_schema(domain: str, scheme: str) -> dict[str, JsonValue]:
    """Return the Detent scope schema pinning a request to ``scheme`` and ``domain``.

    Both, so the grant covers exactly the origin the registration names and the
    dialog showed: detent decomposes a request into ``protocol`` and ``domain``
    among other things, and a rule on the domain alone would also admit the
    other scheme.

    The same shape the bundled additional services use. It is emitted both into
    the catalog projection and, by the gateway extension, into the approval
    effect -- the grant carries its own scope schema so the permissions file it
    lands in is self-contained.
    """
    return {
        "properties": {"domain": {"const": domain}, "protocol": {"const": scheme}},
        "required": ["domain", "protocol"],
    }


def _is_related_domain(hostname: str, domain: str) -> bool:
    """Whether ``hostname`` is ``domain`` itself, a subdomain of it, or a parent of it with at least two labels.

    Parents are admitted because a service often signs in at the domain it hangs
    off (``mcp.example.com`` at ``example.com``), and whoever runs the parent
    delegated the child, so the parent is no less the approved party than the
    domain itself. The two-label floor keeps a bare top-level domain out.
    Siblings (``api.example.com`` for ``mcp.example.com``) are not admitted:
    telling one from an unrelated domain needs a public-suffix list, since
    counting labels would read ``co.uk`` as a shared parent. Mirrored by
    ``isRelatedDomain`` in the gateway extension.

    A host that is read as an IPv4 address is related to nothing but itself:
    ``3.4`` is the address 3.0.0.4, and no parent of ``1.2.3.4``. The
    extension is handed the host its URL parser read, which is that address.
    """
    if hostname == domain:
        return True
    if _HOST_ENDING_IN_A_NUMBER_PATTERN.search(hostname) is not None:
        return False
    if hostname.endswith(f".{domain}"):
        return True
    return domain.endswith(f".{hostname}") and hostname.count(".") >= 1


def _validate_http_url(raw_url: str, field: str) -> SplitResult:
    """Require ``raw_url`` to be an http(s) URL with a host, and return it split.

    The scheme is the user's business -- the dialog names where the browser
    will go -- so either is accepted.
    """
    if not raw_url:
        raise CustomServiceError(f"{field} is required and must be a non-empty string.")
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        raise CustomServiceError(f"{field} is not a valid URL: {raw_url!r}.") from None
    if parsed.scheme.lower() not in SCHEMES or parsed.hostname is None:
        raise CustomServiceError(f"{field} must be an http or https URL. Got {raw_url!r}.")
    # What stands before an ``@`` reads as the host to the eye, and a URL with credentials is one nothing can fetch.
    if "@" in parsed.netloc:
        raise CustomServiceError(f"{field} must not hold a username or a password. Got {raw_url!r}.")
    if _URL_REWRITTEN_CHARACTER_PATTERN.search(raw_url) is not None:
        raise CustomServiceError(f"{field} is not a valid URL: {raw_url!r}.")
    return parsed


def _validate_url_on_domain(raw_url: str, field: str, domain: str) -> None:
    """Require ``raw_url`` to be an http(s) URL on ``domain``, a subdomain or a parent of it.

    The domain check is what keeps a sign-in, and the credentials it captures,
    with the party being approved (see :func:`_is_related_domain`).
    """
    parsed = _validate_http_url(raw_url, field)
    if parsed.hostname is None or not _is_related_domain(parsed.hostname.lower(), domain):
        raise CustomServiceError(
            f"{field} must be on {domain}, a subdomain or a parent domain of it. Got {raw_url!r}."
        )


def _validate_url_on_origin(raw_url: str, field: str, domain: str, scheme: str) -> SplitResult:
    """Require ``raw_url`` to be on the origin a custom service is registered under, and return it split.

    Stricter than :func:`_validate_url_on_domain`: latchkey only injects a
    service's credentials into requests that start with its ``baseApiUrl``,
    which :func:`base_api_url_for_domain` always makes the bare origin, so a
    URL on a subdomain, the other scheme or an explicit port would register a
    sign-in whose credentials no request could ever use.
    """
    parsed = _validate_http_url(raw_url, field)
    try:
        port = parsed.port
    except ValueError:
        raise CustomServiceError(f"{field} is not a valid URL: {raw_url!r}.") from None
    if parsed.scheme.lower() != scheme or parsed.hostname != domain or port is not None:
        raise CustomServiceError(
            f"{field} must be on the origin {custom_service_label(domain, scheme)} itself. Got {raw_url!r}."
        )
    return parsed


def _validate_cookie_capture_params(params: CookieCaptureParams, domain: str) -> None:
    if not params.cookie_keys or any(not key for key in params.cookie_keys):
        raise CustomServiceError("login_flow_params.cookieKeys must name at least one cookie, none empty.")
    if params.cookie_url is not None:
        _validate_url_on_domain(params.cookie_url, "login_flow_params.cookieUrl", domain)


def validate_credential_header(header: str, field: str) -> str:
    """Return ``header`` when it is a credential header line, or raise :class:`CustomServiceError`.

    ``<name>: <anything with {token}>`` on one line, as latchkey requires (a
    header name, a colon, the placeholder after it, no control character but
    HTAB), plus what the gateway must not let a request set: ``Host``, which
    would redirect the credential, and the gateway's own ``X-Latchkey-*``
    headers. Mirrors ``validateCredentialHeader`` in the gateway extension;
    ``field`` names the field in the refusal.
    """
    name, separator, rest = header.partition(":")
    if (
        not separator
        or not HEADER_NAME_PATTERN.fullmatch(name)
        or TOKEN_PLACEHOLDER not in rest
        or _HEADER_CONTROL_CHARACTER_PATTERN.search(rest) is not None
    ):
        raise CustomServiceError(
            f"{field} must be a header line containing {TOKEN_PLACEHOLDER!r}, "
            f"such as 'Authorization: Bearer {TOKEN_PLACEHOLDER}'."
        )
    lowered = name.lower()
    if lowered == _HOST_HEADER_NAME or lowered.startswith(_GATEWAY_HEADER_PREFIX):
        raise CustomServiceError(f"{field} may not set the Host header or an X-Latchkey-* header.")
    return header


def validate_credential_instructions(instructions: str) -> str:
    """Return ``instructions`` when it is a usable note, or raise :class:`CustomServiceError`.

    The agent's note on where the user finds a custom service's credential:
    non-blank text the dialog shows as-is, at most
    ``MAX_CREDENTIAL_INSTRUCTIONS_LENGTH`` characters. Mirrors
    ``validateCredentialInstructions`` in the gateway extension.
    """
    if not instructions.strip():
        raise CustomServiceError("credential_instructions must be a non-empty string.")
    if len(instructions) > MAX_CREDENTIAL_INSTRUCTIONS_LENGTH:
        raise CustomServiceError(
            f"credential_instructions must be at most {MAX_CREDENTIAL_INSTRUCTIONS_LENGTH} characters."
        )
    return instructions


def _validate_token_capture_params(params: TokenCaptureParams, domain: str) -> None:
    _validate_url_on_domain(params.token_url, "login_flow_params.tokenUrl", domain)
    if not params.token_field:
        raise CustomServiceError("login_flow_params.tokenField must be a non-empty string.")
    if params.header is not None:
        validate_credential_header(params.header, "login_flow_params.header")


def _validate_mcp_params(params: McpParams, domain: str, scheme: str) -> None:
    mcp_endpoint = _validate_url_on_origin(params.mcp_endpoint, "login_flow_params.mcpEndpoint", domain, scheme)
    # What the origin publishes about the sign-in is read at this path behind a well-known prefix, and a path that
    # climbs out of the prefix would have any file on the origin vouch for the sign-in's endpoints.
    if _RESOLVED_PATH_SEGMENT_PATTERN.search(mcp_endpoint.path) is not None:
        raise CustomServiceError(
            f"login_flow_params.mcpEndpoint must not hold a '.' or '..' path segment. Got {params.mcp_endpoint!r}."
        )
    _validate_http_url(params.token_endpoint, "login_flow_params.tokenEndpoint")
    _validate_http_url(params.registration_endpoint, "login_flow_params.registrationEndpoint")
    if params.scopes is not None and any(not scope for scope in params.scopes):
        raise CustomServiceError("login_flow_params.scopes must not contain an empty scope.")


def validate_mcp_login_on_domain(domain: str, login_url: str, params: McpParams) -> None:
    """Hold an ``mcp`` login flow's OAuth endpoints to the domain rule, as the capture flows' URLs always are.

    The fallback for an MCP server that publishes no authorization server
    metadata (see :mod:`imbue.mngr_latchkey.mcp_metadata`): with nothing to
    check the endpoints against, keeping them with the approved party is the
    one assurance left that the token endpoint is not the agent's own. Only
    the desktop can tell which case applies, so this runs at approval time,
    not when the request is made.
    """
    _validate_url_on_domain(login_url, "login_url", domain)
    _validate_url_on_domain(params.token_endpoint, "login_flow_params.tokenEndpoint", domain)
    _validate_url_on_domain(params.registration_endpoint, "login_flow_params.registrationEndpoint", domain)


def validate_login_flow(
    domain: str,
    scheme: str,
    login_url: str | None,
    login_flow: LoginFlow | None,
    login_flow_params: Mapping[str, JsonValue] | None,
) -> None:
    """Raise :class:`CustomServiceError` unless the three login fields describe one browser sign-in, or none.

    The fields mirror ``latchkey services register``'s ``--login-url``,
    ``--login-flow`` and ``--login-flow-params``, and so do the rules: a flow
    needs a login URL, and each flow has parameters of its own. The parameters
    are deserialized against latchkey's schema for the flow -- an unknown key
    is a mistake latchkey would carry silently -- and for the capture flows
    every URL among them has to be on ``domain``, a subdomain or a parent of
    it, since that is where the captured credentials go. The ``mcp`` flow is
    different: its MCP endpoint, where the tokens are *used*, has to be on the
    ``scheme://domain`` origin itself (see :func:`_validate_url_on_origin`),
    while its OAuth endpoints are checked against what that origin publishes
    at approval time (:mod:`imbue.mngr_latchkey.mcp_metadata`), falling back
    to :func:`validate_mcp_login_on_domain`, so here they only have to be
    URLs. What passes is registered as the agent sent it.
    """
    if login_url is None and login_flow is None and login_flow_params is None:
        return
    if login_flow is None:
        raise CustomServiceError("login_flow is required when login_url or login_flow_params is given.")
    if login_url is None:
        raise CustomServiceError(f"login_url is required for the {login_flow.value} login flow.")
    if login_flow_params is None:
        raise CustomServiceError(f"login_flow_params is required for the {login_flow.value} login flow.")
    if login_flow is LoginFlow.MCP:
        _validate_http_url(login_url, "login_url")
    else:
        _validate_url_on_domain(login_url, "login_url", domain)
    try:
        match login_flow:
            case LoginFlow.COOKIE_CAPTURE:
                _validate_cookie_capture_params(CookieCaptureParams.model_validate(login_flow_params), domain)
            case LoginFlow.TOKEN_CAPTURE:
                _validate_token_capture_params(TokenCaptureParams.model_validate(login_flow_params), domain)
            case LoginFlow.MCP:
                _validate_mcp_params(McpParams.model_validate(login_flow_params), domain, scheme)
            case unreachable:
                assert_never(unreachable)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'params'}: {error['msg']}" for error in e.errors()
        )
        raise CustomServiceError(f"login_flow_params is not valid for {login_flow.value}: {problems}") from None


def build_custom_service_registration(
    domain: str,
    scheme: str,
    login_url: str | None = None,
    login_flow: LoginFlow | None = None,
    login_flow_params: Mapping[str, JsonValue] | None = None,
    credential_header: str | None = None,
) -> dict[str, JsonValue]:
    """Return the ``registeredServices`` value for a custom service on ``domain``.

    Written in latchkey's own shape, so it lands verbatim under
    ``registeredServices.<name>`` exactly as ``latchkey services register``
    would persist it -- the login fields are its ``--login-url``,
    ``--login-flow`` and ``--login-flow-params``, already checked by
    :func:`validate_login_flow` and passed through as given.

    With no login the service is registered with a ``baseApiUrl`` alone, which
    latchkey reports as connectable via ``latchkey auth set`` -- the
    manual-credential path the permission dialog already renders as a form. A
    ``credential_header`` (already checked by :func:`validate_credential_header`)
    rides the entry under a key of our own, so that form and every re-auth know
    the header the pasted token is sent as; a login flow carries its own shape
    and takes none.
    """
    registration: dict[str, JsonValue] = {"baseApiUrl": base_api_url_for_domain(domain, scheme)}
    if credential_header is not None:
        if login_flow is not None:
            raise CustomServiceError("A custom service takes either a login flow or a credential header, not both.")
        registration[CREDENTIAL_HEADER_REGISTRATION_KEY] = credential_header
    if login_url is None or login_flow is None or login_flow_params is None:
        return registration
    registration["loginUrl"] = login_url
    registration["loginFlow"] = {"name": login_flow.value, "params": dict(login_flow_params)}
    return registration


def registration_login_url(registration: Mapping[str, JsonValue]) -> str | None:
    """Return the browser sign-in URL of a registration, or ``None`` if it has no sign-in.

    The inverse of the ``loginUrl`` :func:`build_custom_service_registration`
    writes, read back for a service that already exists: a second request for
    its origin is shown, and signed in through, the registration this computer
    actually has rather than the login the agent guessed.
    """
    login_url = registration.get("loginUrl")
    return login_url if isinstance(login_url, str) else None


def is_mcp_login_registration(registration: Mapping[str, JsonValue]) -> bool:
    """Whether a registration signs in through latchkey's ``mcp`` login flow."""
    login_flow = registration.get("loginFlow")
    return isinstance(login_flow, dict) and login_flow.get("name") == LoginFlow.MCP


def registration_credential_header(registration: Mapping[str, JsonValue]) -> str | None:
    """Return the header a registration sends a pasted token as, or ``None`` when it names none.

    The inverse of the key :func:`build_custom_service_registration` writes.
    ``None`` means the default bearer header, or a login flow that needs no
    header at all; the caller knows which from :func:`registration_login_url`.
    """
    header = registration.get(CREDENTIAL_HEADER_REGISTRATION_KEY)
    return header if isinstance(header, str) else None


def _registration_login_flow_name(registration: Mapping[str, JsonValue]) -> str | None:
    login_flow = registration.get("loginFlow")
    name = login_flow.get("name") if isinstance(login_flow, dict) else None
    return name if isinstance(name, str) else None


def _comparable_description(registration: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    header: str | None = None
    if _registration_login_flow_name(registration) is None:
        named_header = registration_credential_header(registration)
        header = DEFAULT_CREDENTIAL_HEADER if named_header is None else named_header
    return {
        "baseApiUrl": registration.get("baseApiUrl"),
        "loginUrl": registration.get("loginUrl"),
        "loginFlow": registration.get("loginFlow"),
        "header": header,
    }


def is_same_custom_service_description(left: Mapping[str, JsonValue], right: Mapping[str, JsonValue]) -> bool:
    """Whether two registrations describe one service the same way.

    What a registration describes is its base URL, the page its sign-in opens,
    that sign-in's flow, and the header a typed value is sent under. A service
    with no sign-in that names no header sends the default one, so naming the
    default is no other description. A key neither side reads describes nothing.
    """
    return _comparable_description(left) == _comparable_description(right)


def custom_service_credential_header(registered_services: Mapping[str, JsonValue], service_name: str) -> str | None:
    """Return the header ``service_name``'s registration sends a pasted token as, or ``None``.

    ``registered_services`` is the ``registeredServices`` block of the desktop's
    ``config.json``, the one place the header is recorded. ``None`` for a builtin
    service, for a custom service that named no header, and for one that signs in
    through a browser: in each of those, latchkey's reported credential example
    stands.
    """
    if not is_custom_service_name(service_name):
        return None
    registration = registered_services.get(service_name)
    return registration_credential_header(registration) if isinstance(registration, dict) else None


def single_scope_catalog_entry(
    scope: str, display_name: str, description: str, scope_schema: Mapping[str, JsonValue]
) -> list[dict[str, object]]:
    """Return the ``services.json`` value of a service that exposes one scope and lists no permissions.

    The shape every service without Detent schemas of its own gets -- a custom
    service, or one a latchkey plugin adds: a single-element list, since the
    service has exactly one scope, under which a grant uses Detent's builtin
    catch-all ``any``, which every scope implicitly admits, so there is no
    permission schema to define. The scope schema travels with the entry
    because such a scope is not a detent builtin: any grant referencing it has
    to carry its definition, and this is the only place both the desktop and
    the gateway can read it from.
    """
    return [
        {
            "scope": scope,
            "display_name": display_name,
            "description": description,
            "permissions": [],
            "scope_schema": dict(scope_schema),
        }
    ]


def custom_service_catalog_payload(
    registered_services: Mapping[str, JsonValue],
    shipped_service_names: frozenset[str] = frozenset(),
) -> dict[str, list[dict[str, object]]]:
    """Project the ``custom_``-prefixed registrations into ``services.json``-shaped entries.

    The result matches what
    :func:`imbue.mngr_latchkey.services_catalog.service_infos_from_catalog_payload`
    expects, so the catalog can overlay these on the shipped file without either
    side knowing where the other came from. Each service exposes exactly one
    scope and lists no permissions (see :func:`single_scope_catalog_entry`).

    ``shipped_service_names`` are the names this build already serves; a custom
    entry may never override one, so the overlay only ever *adds*.

    ``config.json`` is hand-editable and shared with latchkey itself, so an
    entry we cannot make sense of is skipped with a warning rather than raising:
    one malformed registration must not take the whole catalog -- and with it
    every *other* service's permission dialog -- down.
    """
    payload: dict[str, list[dict[str, object]]] = {}
    for name, value in registered_services.items():
        if not is_custom_service_name(name):
            continue
        if name in shipped_service_names:
            # The ``custom_`` prefix is meant to keep our names clear of
            # latchkey's, but nothing upstream promises that. If a release ever
            # ships one, latchkey's loader silently skips *our* registration in
            # favour of the builtin -- so say so here rather than let the
            # service quietly stop working.
            logger.warning(
                "Custom service {} is shadowed by a service this build ships; it will not work "
                "until it is recreated under another domain",
                name,
            )
            continue
        if not isinstance(value, dict):
            logger.warning("Ignoring custom service {}: its registration is not a JSON object", name)
            continue
        base_api_url = value.get("baseApiUrl")
        if not isinstance(base_api_url, str):
            logger.warning("Ignoring custom service {}: its registration has no string baseApiUrl", name)
            continue
        domain = domain_from_base_api_url(base_api_url)
        if domain is None:
            logger.warning("Ignoring custom service {}: baseApiUrl {!r} has no host", name, base_api_url)
            continue
        scheme = scheme_from_base_api_url(base_api_url)
        if scheme is None:
            logger.warning("Ignoring custom service {}: baseApiUrl {!r} has no usable scheme", name, base_api_url)
            continue
        payload[name] = single_scope_catalog_entry(
            scope=name,
            display_name=custom_service_label(domain, scheme),
            description=f"Requests to {base_api_url_for_domain(domain, scheme)}.",
            scope_schema=build_custom_service_scope_schema(domain, scheme),
        )
    return payload


def readable_custom_service_entries(registered_services: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """The custom services of a ``registeredServices`` block that this module can make sense of.

    What one gateway's config hands another: the ``custom_``-prefixed entries
    with a readable ``baseApiUrl``, so an unusable entry is never propagated.
    """
    readable = custom_service_catalog_payload(registered_services)
    return {name: registered_services[name] for name in readable}


def without_custom_service_entries(registered_services: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """A ``registeredServices`` block with every custom service left out: the builtin and bundled registrations alone."""
    return {name: value for name, value in registered_services.items() if not is_custom_service_name(name)}
