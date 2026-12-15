"""Verify the web's lifecycle code holds the constants the desktop's backend works with.

On the desktop the backend offers the create form its regions and suggests a new workspace's colour. The web has
no backend, so ``frontend/src/platform/web/lifecycle`` holds its own copy of each rule and of the constants it
reads. A constant changed in one half alone would have the two clients offer different regions or colours to the
same account.

The web names a new workspace's machine itself as well, so the constants of that rule are held to the backend's
here, and ``frontend/host-name-cases.json`` holds the two to the same names.

The web also answers a workspace's settings pages what the backend answers the desktop's, so the name of the share
target that grants the whole workspace is held to the backend's here too. And it reads a workspace's wallpaper
and its apps' icons itself, so what it takes for each is held to what the backend takes, and it checks a pasted
link's address itself, so the time it gives that check is held to the backend's.
"""

import re
from pathlib import Path
from typing import Final

from imbue.minds.desktop_client.host_names import AUTOMATIC_WORKSPACE_NAME_NOUN
from imbue.minds.desktop_client.host_names import _MINDS_HOST_NAME_SLUG_MAX_LENGTH
from imbue.minds.desktop_client.host_names import _NON_SLUG_CHARS_RE
from imbue.minds.desktop_client.host_names import _OWNER_FIRST_NAME_MAX_LENGTH
from imbue.minds.desktop_client.region_preference import IMBUE_CLOUD_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import known_regions_for_provider
from imbue.minds.desktop_client.share_targets import WHOLE_MACHINE_SERVICE
from imbue.minds.desktop_client.sharing_handler import SHARE_READINESS_PROBE_TIMEOUT_SECONDS
from imbue.minds.desktop_client.ui_api_options import _FORBIDDEN_ICON_SUBSTRINGS
from imbue.minds.desktop_client.ui_api_options import _ICON_EVENT_HANDLER_PATTERN
from imbue.minds.desktop_client.ui_api_options import _MAX_ICON_LENGTH
from imbue.minds.desktop_client.wallpaper_cache import ACCEPTED_WALLPAPER_CONTENT_TYPES
from imbue.minds.desktop_client.wallpaper_cache import MAX_WALLPAPER_BYTES
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_color import WORKSPACE_PALETTE

_LIFECYCLE_DIR: Final[Path] = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "platform" / "web" / "lifecycle"
)
_NEAREST_REGION_PATH: Final[Path] = _LIFECYCLE_DIR / "nearestRegion.ts"
_CREATE_COLOR_PATH: Final[Path] = _LIFECYCLE_DIR / "createColor.ts"
_DUPLICATE_NAME_PATH: Final[Path] = _LIFECYCLE_DIR / "duplicateName.ts"
_WORKSPACE_ROUTES_PATH: Final[Path] = _LIFECYCLE_DIR.parents[1] / "workspace" / "routes.ts"
_PICTURES_PATH: Final[Path] = _LIFECYCLE_DIR.parent / "workspace" / "pictures.ts"
_SHARED_WITH_ME_PATH: Final[Path] = _LIFECYCLE_DIR.parents[1] / "connector" / "sharedWithMe.ts"

_STRING_LITERAL: Final[re.Pattern[str]] = re.compile(r'"([^"\\]*)"')


def _items_of(body: str) -> list[str]:
    """The items of an array literal's body, whether it is written on one line or one item to a line."""
    return [item.strip() for item in body.split(",") if item.strip()]


def _string_array(path: Path, name: str) -> list[str]:
    """The strings of ``const <name>: readonly string[] = [...]`` in ``path``, exported or not, in the order written."""
    declaration = re.compile(
        rf"^(?:export )?const {name}: readonly string\[\] = \[(.*?)\];$", re.MULTILINE | re.DOTALL
    )
    bodies = declaration.findall(path.read_text())
    assert len(bodies) == 1, f"expected one {name} array of string literals in {path}"
    literals = [_STRING_LITERAL.fullmatch(item) for item in _items_of(bodies[0])]
    strings = [literal.group(1) for literal in literals if literal is not None]
    assert len(strings) == len(literals), f"{name} in {path} holds something other than a string literal"
    return strings


def _only_capture(path: Path, pattern: str) -> str:
    captures = re.findall(pattern, path.read_text(), re.MULTILINE)
    assert len(captures) == 1, f"expected one match of {pattern} in {path}"
    return captures[0]


def test_the_web_create_form_offers_the_regions_the_desktop_offers_for_imbue_cloud() -> None:
    # The front end writes each region once, as a named constant, and lists the constants.
    region_by_constant = dict(
        re.findall(r'^export const (\w+_REGION) = "([^"]+)";$', _NEAREST_REGION_PATH.read_text(), re.MULTILINE)
    )
    listed_constants = _items_of(
        _only_capture(_NEAREST_REGION_PATH, r"^export const IMBUE_CLOUD_REGIONS: readonly string\[\] = \[([^\]]*)\];$")
    )
    front_end_regions = [region_by_constant[constant] for constant in listed_constants]

    assert front_end_regions == list(known_regions_for_provider(IMBUE_CLOUD_PROVIDER_KEY))


def test_the_web_makes_a_host_name_of_the_characters_and_the_length_the_backend_makes_one_of() -> None:
    front_end_cap = _only_capture(_DUPLICATE_NAME_PATH, r"^export const HOST_NAME_SLUG_MAX_LENGTH = (\d+);$")
    front_end_run = _only_capture(_DUPLICATE_NAME_PATH, r"^const NON_SLUG_RUN = /(.+)/g;$")

    assert int(front_end_cap) == _MINDS_HOST_NAME_SLUG_MAX_LENGTH
    # The front end's pattern carries no flag that ignores case, so the backend's must not either.
    assert front_end_run == _NON_SLUG_CHARS_RE.pattern
    assert _NON_SLUG_CHARS_RE.flags & re.IGNORECASE == 0


def test_the_web_makes_an_automatic_name_of_the_noun_and_owner_name_length_the_backend_makes_one_of() -> None:
    front_end_noun = _only_capture(_DUPLICATE_NAME_PATH, r'^const AUTOMATIC_NAME_NOUN = "([^"]+)";$')
    front_end_owner_cap = _only_capture(_DUPLICATE_NAME_PATH, r"^const OWNER_FIRST_NAME_MAX_LENGTH = (\d+);$")

    assert front_end_noun == AUTOMATIC_WORKSPACE_NAME_NOUN
    assert int(front_end_owner_cap) == _OWNER_FIRST_NAME_MAX_LENGTH


def test_the_web_suggests_a_new_workspace_colour_from_the_backend_palette_in_its_order() -> None:
    front_end_palette = _string_array(_CREATE_COLOR_PATH, "WORKSPACE_PALETTE")

    # The suggestion walks the palette from its first entry, so the order is part of the rule.
    assert front_end_palette == list(WORKSPACE_PALETTE.values())


def test_the_web_names_each_palette_colour_as_the_backend_does() -> None:
    front_end_names = _string_array(_CREATE_COLOR_PATH, "WORKSPACE_PALETTE_NAMES")

    # A workspace's settings offer each colour by its name, and the two arrays are read side by side.
    assert front_end_names == list(WORKSPACE_PALETTE.keys())


def test_the_web_shares_the_whole_workspace_under_the_name_the_backend_does() -> None:
    front_end_name = _only_capture(_WORKSPACE_ROUTES_PATH, r'^export const WORKSPACE_SHELL_SERVICE_NAME = "([^"]+)";$')

    assert front_end_name == WHOLE_MACHINE_SERVICE


def test_the_web_draws_a_workspace_with_no_colour_in_the_backend_default() -> None:
    front_end_default = _only_capture(_CREATE_COLOR_PATH, r'^export const DEFAULT_WORKSPACE_COLOR = "([^"]+)";$')

    assert front_end_default == DEFAULT_WORKSPACE_COLOR


def test_the_web_takes_for_a_wallpaper_what_the_backends_cache_takes() -> None:
    mebibytes = _only_capture(_PICTURES_PATH, r"^export const MAX_WALLPAPER_BYTES = (\d+) \* 1024 \* 1024;$")

    assert set(_string_array(_PICTURES_PATH, "ACCEPTED_WALLPAPER_CONTENT_TYPES")) == ACCEPTED_WALLPAPER_CONTENT_TYPES
    assert int(mebibytes) * 1024 * 1024 == MAX_WALLPAPER_BYTES


def test_the_web_takes_for_an_apps_icon_what_the_backend_serves_as_one() -> None:
    longest = _only_capture(_PICTURES_PATH, r"^const MAX_ICON_LENGTH = (\d+);$")
    event_handler = _only_capture(_PICTURES_PATH, r"^const ICON_EVENT_HANDLER_PATTERN = /(.+)/i;$")

    assert int(longest) == _MAX_ICON_LENGTH
    assert _string_array(_PICTURES_PATH, "FORBIDDEN_ICON_SUBSTRINGS") == list(_FORBIDDEN_ICON_SUBSTRINGS)
    # The front end's pattern is written with the flag that ignores case, as the backend's is compiled.
    assert event_handler == _ICON_EVENT_HANDLER_PATTERN.pattern
    assert _ICON_EVENT_HANDLER_PATTERN.flags & re.IGNORECASE


def test_the_web_gives_the_check_of_a_pasted_link_the_time_the_backend_gives_it() -> None:
    milliseconds = _only_capture(_SHARED_WITH_ME_PATH, r"^export const SHARE_ORIGIN_ASK_LIMIT_MS = (\d+);$")

    assert int(milliseconds) == SHARE_READINESS_PROBE_TIMEOUT_SECONDS * 1000
