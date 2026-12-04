"""Verify the latchkey CLI bundled with the Electron app satisfies mngr_latchkey's floor.

The Electron shell ships its own copy of the upstream ``latchkey`` CLI (the
``latchkey`` entry under ``dependencies`` in ``apps/minds/package.json``) and
hands its path to ``minds run`` via ``MINDS_LATCHKEY_BINARY``. ``minds run``
then calls ``Latchkey.initialize()``, which refuses any binary older than
:data:`imbue.mngr_latchkey.core.LATCHKEY_MIN_VERSION`.

Raising that floor without also bumping the bundled dependency ships an app
that rejects its own latchkey: every startup fails with ``LatchkeyVersionError``.
This test reads both pins and asserts the bundled one is new enough.

A packaged app also ships the doorway (``libs/doorway``), which loads that same
bundled latchkey as a library. The app's build refuses a doorway built against
another latchkey, which is too late to learn of it, so the two pins are held
together here. The doorway loads the permission library that latchkey depends
on (``@imbue-ai/detent``) from the app's bundle too, so its pin of that library
is held to the version the app's lockfile resolves in the same way.
"""

import json
import re
from pathlib import Path
from typing import Final

from packaging.version import Version

from imbue.mngr_latchkey.core import LATCHKEY_MIN_VERSION

_PACKAGE_JSON_PATH: Final[Path] = Path(__file__).resolve().parents[2] / "package.json"
_DOORWAY_PACKAGE_JSON_PATH: Final[Path] = Path(__file__).resolve().parents[4] / "libs" / "doorway" / "package.json"
_LOCKFILE_PATH: Final[Path] = Path(__file__).resolve().parents[2] / "pnpm-lock.yaml"
_DETENT_PACKAGE_NAME: Final[str] = "@imbue-ai/detent"
# A package the lockfile resolves, as its entry is keyed.
_LOCKED_DETENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"^  '{re.escape(_DETENT_PACKAGE_NAME)}@([^'(]+)':$", re.MULTILINE
)

# The dependency is pinned as a caret/tilde range (``^3.3.0``, ``~3.3.0``) or as
# an exact version (``3.3.0``); all three resolve to something no older than the
# version they name, which is the floor this test compares against. Any other
# range shape would make that reasoning invalid, so it fails the match instead.
_LATCHKEY_SPECIFIER_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[\^~]?(\d+\.\d+\.\d+)$")


def _bundled_latchkey_specifier_and_floor() -> tuple[str, Version]:
    """The latchkey dependency of ``apps/minds/package.json`` as written, and the oldest version it resolves to."""
    specifier = json.loads(_PACKAGE_JSON_PATH.read_text())["dependencies"]["latchkey"]
    match = _LATCHKEY_SPECIFIER_PATTERN.match(specifier)
    assert match is not None, (
        f"The latchkey dependency in {_PACKAGE_JSON_PATH} is pinned as {specifier!r}, which is "
        "neither an exact version nor a caret/tilde range; this test cannot tell which binary the "
        "app would bundle. Pin it as ^X.Y.Z, ~X.Y.Z or X.Y.Z."
    )
    return specifier, Version(match.group(1))


def test_bundled_latchkey_is_at_least_the_minimum_version_mngr_latchkey_accepts() -> None:
    """``apps/minds/package.json``'s latchkey pin must be >= ``LATCHKEY_MIN_VERSION``."""
    specifier, bundled_floor = _bundled_latchkey_specifier_and_floor()
    minimum = Version(LATCHKEY_MIN_VERSION)
    assert bundled_floor >= minimum, (
        f"The Imbue Studio app bundles latchkey {specifier}, but mngr_latchkey requires at least "
        f"{LATCHKEY_MIN_VERSION} (LATCHKEY_MIN_VERSION); Latchkey.initialize() would reject the "
        "bundled binary. Bump the package.json dependency (and refresh pnpm-lock.yaml)."
    )


def test_bundled_latchkey_is_the_one_the_doorway_is_built_against() -> None:
    """The app's latchkey pin names the exact version ``libs/doorway/package.json`` depends on."""
    specifier, bundled_floor = _bundled_latchkey_specifier_and_floor()
    doorway_pin = json.loads(_DOORWAY_PACKAGE_JSON_PATH.read_text())["dependencies"]["latchkey"]

    assert bundled_floor == Version(doorway_pin), (
        f"The Imbue Studio app bundles latchkey {specifier}, but the doorway it ships is built and tested "
        f"against latchkey {doorway_pin} ({_DOORWAY_PACKAGE_JSON_PATH}), and loads the app's copy as a "
        "library. Bump the two together (see the bump-latchkey skill)."
    )


def test_bundled_detent_is_the_one_the_doorway_is_built_against() -> None:
    """The app's lockfile resolves one ``@imbue-ai/detent``, the exact version ``libs/doorway/package.json`` depends on."""
    bundled_versions = set(_LOCKED_DETENT_PATTERN.findall(_LOCKFILE_PATH.read_text()))
    doorway_pin = json.loads(_DOORWAY_PACKAGE_JSON_PATH.read_text())["dependencies"][_DETENT_PACKAGE_NAME]

    assert bundled_versions == {doorway_pin}, (
        f"The Imbue Studio app bundles {_DETENT_PACKAGE_NAME} {sorted(bundled_versions)} ({_LOCKFILE_PATH}), but the "
        f"doorway it ships is built and tested against {doorway_pin} ({_DOORWAY_PACKAGE_JSON_PATH}), and loads the "
        "app's copy as a library. Bump the two together (see the bump-latchkey skill)."
    )
