"""Read-only access to the bundled latchkey service catalog (``services.json``).

``services.json`` ships beside the gateway permissions extension
(``imbue.mngr_latchkey.extensions``). It is a JSON object keyed by *raw*
canonical service name (``slack``, ``github``, ``google-gmail``, ...).
Each value is a list of scope entries, each with a ``scope`` field naming
the Detent scope schema -- the very string that appears as a rule key in
a per-host ``permissions.json`` (``{"slack-api": [...]}``) and that an
agent's permission request carries -- plus a human-readable
``display_name``, an optional ``description`` (Detent's ``$comment``),
and the ``permissions`` under the scope (each with its own optional
description, and marked ``is_implicit`` where it is not a choice). A
single service may expose more than one scope (e.g.
``github`` -> ``github-rest-api``, ``github-git``).

The file is generated (see ``scripts/generate_services_json.py``) from detent's
builtin request schemas *plus* minds' own additional (custom) services, so this
module -- and the gateway extensions that read the same file -- never have to
know which of the two a service came from.

A permission the file marks ``is_implicit`` is a protocol handshake (an MCP
session, a JMAP session document) that no client can skip and that grants no
content by itself. It is never offered as a choice: :class:`ServicePermissionInfo`
keeps it out of ``permission_schemas`` and lists it under
``implicit_permission_schemas`` instead, and every writer of a grant built from
chosen permissions adds it to any non-empty permission set through
:meth:`ServicePermissionInfo.with_implicit_permissions`.

This module is the single chokepoint for that file. All access goes
through :class:`ServicesCatalog`, which serves two layers:

* The credential-sync path (:mod:`imbue.mngr_latchkey.remote`) uses
  :meth:`ServicesCatalog.services_for_permissions` /
  :meth:`ServicesCatalog.all_service_names` to map the scopes a host has
  been granted back to the canonical service names whose credentials
  should be shipped to that host.
* The desktop permission dialog uses :meth:`ServicesCatalog.get` /
  :meth:`ServicesCatalog.get_by_scope` / :meth:`ServicesCatalog.as_mapping`
  (returning :class:`ServicePermissionInfo`) to render a granted scope
  with its display name and the checkbox list of grantable permissions.
  A surface that names the service as a whole rather than one of its
  scopes reads ``ServicePermissionInfo.service_display_name``.

The dialog used to fetch this from the running gateway's
``GET /permissions/available`` endpoint, but that endpoint was a pure
pass-through of this same file, so the catalog now reads the bundled file
directly -- no gateway, no network, no liveness coupling.

The file is trusted package data copied verbatim into the wheel, so a
missing or malformed file is a packaging bug; it surfaces as
:class:`ServiceCatalogError` rather than being silently tolerated.
"""

from collections.abc import Mapping
from collections.abc import Sequence
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Final
from typing import Self

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import TypeAdapter
from pydantic import ValidationError
from pydantic import model_validator

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr_latchkey.account_scopes import list_account_grants
from imbue.mngr_latchkey.account_scopes import resolved_schema_names
from imbue.mngr_latchkey.core import custom_service_registration_entries_of_every_machine
from imbue.mngr_latchkey.core import read_registered_services
from imbue.mngr_latchkey.custom_services import custom_service_catalog_payload
from imbue.mngr_latchkey.service_plugins import KNOWN_SERVICE_PLUGINS
from imbue.mngr_latchkey.service_plugins import service_plugin_catalog_payload
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig

# Package and filename of the bundled catalog. Kept in sync with the copy
# ``core.materialize_bundled_extensions`` ships into the gateway's
# ``LATCHKEY_DIRECTORY/extensions`` directory at spawn time -- both read
# the same source file out of this package.
_EXTENSIONS_PACKAGE: Final[str] = "imbue.mngr_latchkey.extensions"
_SERVICES_CATALOG_FILENAME: Final[str] = "services.json"

# Detent's wildcard *scope* key. A rule keyed ``any`` (e.g. the admin
# ``{"any": ["any"]}`` grant) authorizes every service, so a host
# carrying it resolves to the full catalog rather than a finite subset.
_WILDCARD_SCOPE: Final[str] = "any"

# Detent's catch-all *permission* schema. It matches every request, so a
# rule like ``{"slack-api": ["any"]}`` grants all Slack access. The
# catalog file never lists it (every scope implicitly admits it); the
# dialog injects it as an opt-in, never-pre-checked option. It is the
# stored/wire value; the dialog presents it to users as ``all`` (see
# the handlers' template layer) for clarity.
WILDCARD_PERMISSION_NAME: Final[str] = "any"


class ServiceCatalogError(RuntimeError):
    """Raised when the bundled ``services.json`` is missing or malformed.

    A standalone :class:`RuntimeError` subclass (not a ``LatchkeyError``)
    so this module stays import-light and free of a dependency on
    ``core``; callers that need a package-shaped error should catch this
    and re-raise.
    """


class InvalidServicesCatalogError(ValueError):
    """Raised when a :class:`ServicesCatalog` is built with fields that cannot answer together.

    A ``ValueError`` subclass so pydantic reports it as a ``ValidationError``
    at construction, the way :class:`~imbue.mngr_latchkey.desktop_egress.DesktopEgressError` is.
    """


class _AvailablePermission(FrozenModel):
    """A single permission schema under a scope and its plain-English summary; a choice unless marked implicit."""

    name: str = Field(min_length=1, description="Detent permission schema name (e.g. ``slack-read-all``).")
    description: str = Field(
        default="", description="Plain-English summary of the permission (Detent's ``$comment``)."
    )
    is_implicit: bool = Field(
        default=False,
        description="Whether the permission is a handshake every grant under the scope carries rather than a choice.",
    )


class _ServiceScopeEntry(FrozenModel):
    """One scope a service exposes, as modeled from a ``services.json`` entry.

    ``extra="ignore"`` tolerates forward-compatible fields the file might
    grow without breaking the load.
    """

    model_config = ConfigDict(extra="ignore")

    scope: str = Field(min_length=1, description="Detent scope schema name; appears as a permissions rule key.")
    display_name: str = Field(min_length=1, description="Human-readable label shown in the dialog header.")
    service_display_name: str = Field(
        default="",
        description="Label for the service as a whole; absent when it is just ``display_name``.",
    )
    description: str = Field(default="", description="Plain-English summary of the scope (Detent's ``$comment``).")
    permissions: tuple[_AvailablePermission, ...] = Field(
        default=(),
        description=(
            "Permission schemas under this scope, each with its summary: the choices the user can grant "
            "plus any implicit ones."
        ),
    )
    scope_schema: Mapping[str, JsonValue] | None = Field(
        default=None,
        description=(
            "Definition of the scope itself, for scopes detent does not ship. Shipped scopes leave "
            "this unset and resolve as builtins; a custom service carries its domain-pinned schema "
            "here so a grant naming the scope can define what it refers to."
        ),
    )


class ServicePermissionInfo(FrozenModel):
    """Dialog-facing description of a single scope's permission surface.

    ``name`` is the raw service name (e.g. ``slack``); ``scope`` is the
    Detent scope schema (e.g. ``slack-api``) that an agent's permission
    request actually carries.
    """

    name: str = Field(description="Raw service name (e.g. 'slack', 'google-gmail').")
    scope: str = Field(description="Detent scope schema; matches the request event's ``scope`` field.")
    display_name: str = Field(description="Human-readable label for this *scope*, shown as the dialog header.")
    service_display_name: str = Field(
        description="Human-readable label for the *service*, shown wherever a whole connection is named.",
    )
    description: str = Field(
        default="", description="Plain-English summary of the scope (Detent's ``$comment``); empty when unknown."
    )
    permission_schemas: tuple[str, ...] = Field(
        description=(
            "Detent permission schemas the user can grant for this scope. The catch-all "
            "``any`` schema is always injected at index 0 as an available option (not "
            "pre-checked) so the user can opt into unrestricted access if they want. "
            "Implicit permissions are not among them."
        ),
    )
    implicit_permission_schemas: tuple[str, ...] = Field(
        default=(),
        description=(
            "Detent permission schemas every non-empty grant under this scope carries without being "
            "chosen: the protocol handshake a client cannot skip. Empty for most scopes."
        ),
    )
    permission_names_in_catalog_order: tuple[str, ...] = Field(
        description=(
            "Every permission schema the catalog lists for this scope, the implicit ones among the choices, "
            "in the catalog's order. The catch-all ``any`` is not among them."
        ),
    )
    description_by_permission_name: Mapping[str, str] = Field(
        default_factory=dict,
        description=(
            "Plain-English summary per permission schema name (Detent's ``$comment``), implicit ones "
            "included. Permissions without a summary are omitted; the injected ``any`` never has one."
        ),
    )
    scope_schema: Mapping[str, JsonValue] | None = Field(
        default=None,
        description=(
            "Definition of the scope, for scopes detent does not ship (custom services). "
            "Pass it to :func:`imbue.mngr_latchkey.account_scopes.build_account_grant` so the "
            "written grant defines the scope its rule refers to; ``None`` for shipped scopes."
        ),
    )

    def with_implicit_permissions(self, chosen_permissions: Sequence[str]) -> tuple[str, ...]:
        """The permission set to write for a grant of ``chosen_permissions``.

        A non-empty choice is followed by the scope's implicit permissions, so the
        handshake the chosen ones depend on is always granted with them; an empty
        choice stays empty, so revoking the last chosen permission revokes the
        handshake too rather than leaving a rule that grants nothing usable.
        """
        if not chosen_permissions:
            return ()
        return tuple(dict.fromkeys((*chosen_permissions, *self.implicit_permission_schemas)))


class ServiceAccountGrant(FrozenModel):
    """One per-account grant from a permissions file, resolved to its catalog service.

    The single shape every reader of "which service accounts have been granted
    what" works from -- the connectors settings page, the permission dialog's
    pre-check, and the revoke paths. It is derived from the *structure* of the
    file's schemas (see :func:`imbue.mngr_latchkey.account_scopes.list_account_grants`),
    so nothing downstream has to interpret a rule key.
    """

    service_name: str = Field(description="Canonical latchkey service name (e.g. ``slack``).")
    scope: str = Field(description="Detent scope the grant composes (e.g. ``slack-api``).")
    account: str = Field(
        description='Latchkey account the grant is pinned to (``""`` for the unnamed default account).',
    )
    rule_key: str = Field(
        description="Opaque key of the rule in the file; pass it back to the gateway to rewrite or delete it.",
    )
    permissions: tuple[str, ...] = Field(description="Permission schema names granted under the rule.")


# The catalog is a JSON object keyed by canonical service name, each value
# a list of scope entries. A module-level adapter validates both the
# bundled file and any in-memory payload tests inject.
_CATALOG_ADAPTER: Final = TypeAdapter(dict[str, list[_ServiceScopeEntry]])


def _service_info_from_entry(name: str, entry: _ServiceScopeEntry) -> ServicePermissionInfo:
    """Translate a validated scope entry into a dialog-facing record.

    Prepends the catch-all ``any`` schema as the first available option,
    deduplicating in case the file lists it explicitly. The dialog
    renders it as an opt-in choice, not a pre-checked default. Implicit
    permissions are set aside rather than offered. Per-schema descriptions
    are carried over so the dialog can show them.
    """
    permission_schemas: tuple[str, ...] = (WILDCARD_PERMISSION_NAME,) + tuple(
        permission.name
        for permission in entry.permissions
        if permission.name != WILDCARD_PERMISSION_NAME and not permission.is_implicit
    )
    implicit_permission_schemas = tuple(permission.name for permission in entry.permissions if permission.is_implicit)
    description_by_permission_name = {
        permission.name: permission.description for permission in entry.permissions if permission.description
    }
    return ServicePermissionInfo(
        name=name,
        scope=entry.scope,
        display_name=entry.display_name,
        service_display_name=entry.service_display_name or entry.display_name,
        description=entry.description,
        permission_schemas=permission_schemas,
        implicit_permission_schemas=implicit_permission_schemas,
        permission_names_in_catalog_order=tuple(
            permission.name for permission in entry.permissions if permission.name != WILDCARD_PERMISSION_NAME
        ),
        description_by_permission_name=description_by_permission_name,
        scope_schema=entry.scope_schema,
    )


def _build_catalog(validated: Mapping[str, list[_ServiceScopeEntry]]) -> dict[str, tuple[ServicePermissionInfo, ...]]:
    """Translate validated scope entries into dialog-facing records keyed by service name."""
    return {
        name: tuple(_service_info_from_entry(name, entry) for entry in entries) for name, entries in validated.items()
    }


def service_infos_from_catalog_payload(
    payload: Mapping[str, object],
) -> dict[str, tuple[ServicePermissionInfo, ...]]:
    """Validate a raw ``services.json``-shaped payload into dialog-facing records.

    Intended for tests that want a controlled catalog without depending
    on the shipped file. Raises :class:`ServiceCatalogError` if the
    payload does not match the catalog schema.
    """
    try:
        validated = _CATALOG_ADAPTER.validate_python(dict(payload))
    except ValidationError as e:
        raise ServiceCatalogError(f"Catalog payload is malformed: {e}") from e
    return _build_catalog(validated)


@cache
def _load_bundled_catalog() -> Mapping[str, tuple[ServicePermissionInfo, ...]]:
    """Read, validate, and translate the bundled ``services.json`` (cached once per process)."""
    resource = resources.files(_EXTENSIONS_PACKAGE).joinpath(_SERVICES_CATALOG_FILENAME)
    try:
        raw = resource.read_text(encoding="utf-8")
    except OSError as e:
        raise ServiceCatalogError(f"Could not read bundled {_SERVICES_CATALOG_FILENAME}: {e}") from e
    try:
        validated = _CATALOG_ADAPTER.validate_json(raw)
    except ValidationError as e:
        raise ServiceCatalogError(f"Bundled {_SERVICES_CATALOG_FILENAME} is malformed: {e}") from e
    catalog = _build_catalog(validated)
    logger.debug("Loaded latchkey services catalog with {} service(s) from bundled file", len(catalog))
    return catalog


class ServicesCatalog(FrozenModel):
    """The single access point for the service catalog: what this install can reach, right now.

    Both consumers go through this class: the desktop permission dialog
    (:meth:`get` / :meth:`get_by_scope` / :meth:`as_mapping`) and the
    credential-sync path (:meth:`services_for_permissions` /
    :meth:`all_service_names`).

    It holds no catalog of its own -- every accessor calls :meth:`_load`, which
    answers from the file as it stands at that moment. The object is therefore
    a *question*, not a snapshot, and it is frozen because there is nothing
    left to mutate. That is what lets minds hold one of these for the life of
    the process while the user keeps creating services: there is no remembered
    answer that could disagree with the file, and so nothing to invalidate.

    Production constructs one over the desktop's latchkey directory with
    ``is_including_every_machine=True`` -- the shipped catalog plus the custom
    services of every machine this computer manages -- and derives a machine's
    own by rebinding ``latchkey_directory`` to that machine's store with the
    flag off. The shipped half is read and validated once per process by
    :func:`_load_bundled_catalog`. Tests pass an explicit ``catalog_override``
    -- typically via :meth:`from_catalog_payload` -- to avoid depending on the
    shipped file.

    Unlike the previous gateway-backed implementation, there is no fetch
    that can fail at runtime: the catalog is local package data, so a
    load failure is a packaging bug that surfaces as
    :class:`ServiceCatalogError`.
    """

    catalog_override: Mapping[str, tuple[ServicePermissionInfo, ...]] | None = Field(
        default=None,
        description="Explicit catalog for tests; when None, the bundled services.json is used.",
    )
    latchkey_directory: Path | None = Field(
        default=None,
        description=(
            "Latchkey directory whose ``config.json`` carries the user-created custom services to "
            "overlay on the shipped catalog: the desktop's own, for the services registered on this "
            "computer's machine, or a machine store's, for the ones registered on the remote machine it "
            "mirrors. The services of the latchkey plugins this build pins (see "
            ":mod:`imbue.mngr_latchkey.service_plugins`), installed on every machine, are overlaid too. When "
            "None the catalog is the shipped file alone -- which is what a surface wants when it means 'the "
            "services this build ships' (the onboarding carousel) rather than 'the services this machine can "
            "reach'."
        ),
    )
    is_including_every_machine: bool = Field(
        default=False,
        description=(
            "Whether the overlay is the union of the custom services registered on every machine this "
            "computer manages (its own and each machine store's under ``latchkey_directory``) rather than "
            "``latchkey_directory``'s alone. What the surfaces that name a service as a whole want -- a "
            "pending request's display name, whichever machine it is for -- and what the desktop gateway's "
            "catalog is materialized from; a surface that offers or connects services on one machine wants "
            "that machine's own. Meaningless without a ``latchkey_directory``, so refused with one of None."
        ),
    )

    @model_validator(mode="after")
    def _union_needs_a_directory(self) -> Self:
        if self.is_including_every_machine and self.latchkey_directory is None:
            raise InvalidServicesCatalogError(
                "is_including_every_machine needs a latchkey_directory whose machine stores to include"
            )
        return self

    def _load(self) -> dict[str, tuple[ServicePermissionInfo, ...]]:
        """Return the catalog keyed by service name, as it is *right now*.

        Nothing is stored on the instance, so there is no cached view to go
        stale and nothing to invalidate. That matters because this object
        outlives the thing it describes: minds builds one catalog when it
        starts and keeps it for the life of the process, while the user's
        approvals keep rewriting the file the custom half comes from. A
        remembered answer would leave a just-approved service invisible on
        every surface until a restart.

        The expensive half is remembered where it is actually constant:
        :func:`_load_bundled_catalog` reads and validates the shipped file once
        per process. What this does per call is copy that mapping, read one
        small JSON file, and project however many custom services it holds --
        usually none.
        """
        catalog = dict(self.catalog_override if self.catalog_override is not None else _load_bundled_catalog())
        if self.latchkey_directory is None:
            return catalog
        catalog.update(
            service_infos_from_catalog_payload(
                service_plugin_catalog_payload(frozenset(catalog), KNOWN_SERVICE_PLUGINS)
            )
        )
        registered = (
            custom_service_registration_entries_of_every_machine(self.latchkey_directory)
            if self.is_including_every_machine
            else read_registered_services(self.latchkey_directory)
        )
        catalog.update(self._custom_service_catalog(registered, frozenset(catalog)))
        return catalog

    def _load_by_scope(self) -> dict[str, ServicePermissionInfo]:
        """Return the same catalog indexed by Detent scope rather than service name."""
        return {info.scope: info for infos in self._load().values() for info in infos}

    def _custom_service_catalog(
        self, registered_services: Mapping[str, JsonValue], shipped_service_names: frozenset[str]
    ) -> Mapping[str, tuple[ServicePermissionInfo, ...]]:
        """Project a ``registeredServices`` block into the services to overlay.

        The overlay only ever *adds* names. A custom service cannot shadow a
        shipped one, because its name carries a prefix no shipped service uses
        and the request that creates it is refused when any catalog scope
        already pins its domain.
        """
        payload = custom_service_catalog_payload(registered_services, shipped_service_names)
        if not payload:
            return {}
        return service_infos_from_catalog_payload(payload)

    def get(self, service_name: str) -> tuple[ServicePermissionInfo, ...]:
        """Return the catalog entries for the raw service name (empty tuple if unknown).

        A service may expose more than one Detent scope, so this returns
        one :class:`ServicePermissionInfo` per scope.
        """
        return self._load().get(service_name, ())

    def get_by_scope(self, scope: str) -> ServicePermissionInfo | None:
        """Return the catalog entry whose ``scope`` schema matches, or ``None``.

        The permission request stream carries the scope schema (e.g.
        ``slack-api``), not the service name, so dialog rendering looks up
        the matching entry by scope.
        """
        return self._load_by_scope().get(scope)

    def list_service_account_grants(self, config: LatchkeyPermissionsConfig) -> tuple[ServiceAccountGrant, ...]:
        """Return every per-account service grant in ``config``, in file order.

        Reads each rule's *schema* to recover the (scope, account) pair it gates
        (see :mod:`imbue.mngr_latchkey.account_scopes`) and keeps the ones whose
        scope belongs to a catalog service. Rules that are not per-account
        service grants -- the gateway-self scopes, the minds-api-proxy gate,
        anything hand-edited -- are skipped.

        This is the one place that turns a permissions file into "service X,
        account Y, these permissions"; callers filter or group the result rather
        than looking at rule keys themselves.
        """
        by_scope = self._load_by_scope()
        grants: list[ServiceAccountGrant] = []
        for grant in list_account_grants(config):
            info = by_scope.get(grant.scope)
            if info is None:
                logger.debug("Ignoring grant for non-catalog scope {} in permissions file", grant.scope)
                continue
            grants.append(
                ServiceAccountGrant(
                    service_name=info.name,
                    scope=grant.scope,
                    account=grant.account,
                    rule_key=grant.rule_key,
                    permissions=grant.permissions,
                )
            )
        return tuple(grants)

    def as_mapping(self) -> Mapping[str, tuple[ServicePermissionInfo, ...]]:
        """Return the catalog as a read-only mapping keyed by service name."""
        return self._load()

    def all_service_names(self) -> frozenset[str]:
        """Return every canonical service name present in the catalog."""
        return frozenset(self._load())

    def services_for_permissions(self, config: LatchkeyPermissionsConfig) -> frozenset[str]:
        """Resolve the canonical service names a permissions config grants access to.

        Each rule in ``config.rules`` is a single-key ``{scope: [permission,
        ...]}`` object whose key is a Detent schema name -- either a scope from
        the catalog directly, or a generated per-account schema that *composes*
        one (see :mod:`imbue.mngr_latchkey.account_scopes`). Which service a
        rule needs is therefore resolved through the schema graph -- the key
        plus the transitive ``$ref`` closure of its definition -- rather than by
        reading anything into the key's name: credentials are stored and shipped
        per service, so a grant for any one account still requires the whole
        service's store.

        Names that are not third-party service scopes -- minds' own internal
        scopes (``minds-api-proxy-unauthorized``, the gateway-self schemas,
        ...) -- are simply absent from the catalog and contribute no service.
        The Detent wildcard scope (``any``) grants every service and therefore
        resolves to the full catalog.

        Returns an empty set for a deny-all config (no rules), which is the
        safe default: a host with no grants has no credentials shipped to it.
        """
        by_scope = self._load_by_scope()
        rule_keys = [next(iter(rule)) for rule in config.rules if len(rule) == 1]
        schema_names = frozenset(
            name for rule_key in rule_keys for name in resolved_schema_names(rule_key, config.schemas)
        )
        if _WILDCARD_SCOPE in schema_names:
            return self.all_service_names()
        return frozenset(by_scope[name].name for name in schema_names if name in by_scope)

    @classmethod
    def from_catalog_payload(cls, payload: Mapping[str, object]) -> "ServicesCatalog":
        """Build a catalog from a raw ``services.json``-shaped payload (for tests)."""
        return cls(catalog_override=service_infos_from_catalog_payload(payload))
