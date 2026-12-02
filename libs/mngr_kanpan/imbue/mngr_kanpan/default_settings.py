import importlib.resources
import tomllib
from collections.abc import Mapping
from typing import Any
from typing import Final

from imbue import mngr_kanpan
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr_kanpan.data_source import PLUGIN_NAME
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig

DEFAULT_SETTINGS_FILE_NAME: Final[str] = "default_settings.toml"
_DEFAULT_SETTINGS_DESCRIPTION: Final[str] = f"kanpan's default settings ({DEFAULT_SETTINGS_FILE_NAME})"
# Settings whose default belongs to another setting's default, and so is dropped once the user sets that other one.
_DEFAULT_TRAVELS_WITH: Final[Mapping[str, str]] = {"section_order": "sections"}


class KanpanDefaultSettingsError(KanpanConfigError):
    """Raised when the default settings file kanpan ships is malformed."""

    ...


def read_default_settings_text() -> str:
    """The default settings file as it ships inside the package."""
    return importlib.resources.files(mngr_kanpan).joinpath(DEFAULT_SETTINGS_FILE_NAME).read_text()


@pure
def _sole_entry(table: Any, key: str) -> Any:
    """`table[key]` when `table` is a table holding that key alone, else None."""
    return table[key] if isinstance(table, dict) and set(table) == {key} else None


@pure
def parse_default_settings(default_settings_text: str) -> dict[str, Any]:
    """The `[plugins.kanpan]` table of a default settings file, checked to set only settings left unset in code."""
    try:
        raw_settings = tomllib.loads(default_settings_text)
    except tomllib.TOMLDecodeError as e:
        raise KanpanDefaultSettingsError(f"{_DEFAULT_SETTINGS_DESCRIPTION} are not valid TOML: {e}") from e
    kanpan_table = _sole_entry(_sole_entry(raw_settings, "plugins"), PLUGIN_NAME)
    if not isinstance(kanpan_table, dict):
        raise KanpanDefaultSettingsError(f"{_DEFAULT_SETTINGS_DESCRIPTION} must hold a [plugins.kanpan] table alone")
    for key in kanpan_table:
        field_info = KanpanPluginConfig.model_fields.get(key)
        if field_info is None:
            raise KanpanDefaultSettingsError(
                f"{_DEFAULT_SETTINGS_DESCRIPTION} set plugins.kanpan.{key}, which is not a kanpan setting"
            )
        if field_info.default is not None or field_info.default_factory is not None:
            raise KanpanDefaultSettingsError(
                f"{_DEFAULT_SETTINGS_DESCRIPTION} set plugins.kanpan.{key}, which has a default in code; "
                "a setting the file sets must default to None there"
            )
    return kanpan_table


@pure
def _layer_setting(default_value: Any, user_value: Any) -> Any:
    """The user's value over the default one: tables merge key by key, and any other value the user sets wins."""
    if user_value is None:
        return default_value
    if isinstance(default_value, Mapping) and isinstance(user_value, Mapping):
        return {
            **default_value,
            **{key: _layer_setting(default_value.get(key), value) for key, value in user_value.items()},
        }
    return user_value


@pure
def _is_default_dropped(key: str, user_value_by_key: Mapping[str, Any]) -> bool:
    """Whether the user set the setting the default for `key` travels with."""
    lead_key = _DEFAULT_TRAVELS_WITH.get(key)
    return lead_key is not None and user_value_by_key[lead_key] is not None


@pure
def apply_default_settings(
    plugin_config: KanpanPluginConfig, default_settings: Mapping[str, Any]
) -> KanpanPluginConfig:
    """The plugin config layered over the default settings `parse_default_settings` returned."""
    user_value_by_key = dict(plugin_config)
    return plugin_config.model_copy_update(
        *(
            (key, _layer_setting(default_value, user_value_by_key[key]))
            for key, default_value in default_settings.items()
            if not _is_default_dropped(key, user_value_by_key)
        )
    )


def layer_over_default_settings(plugin_config: KanpanPluginConfig) -> KanpanPluginConfig:
    """`plugin_config` over the default settings file kanpan ships."""
    return apply_default_settings(plugin_config, parse_default_settings(read_default_settings_text()))


def load_kanpan_plugin_config(mngr_ctx: MngrContext) -> KanpanPluginConfig:
    """Kanpan's settings: the user's merged mngr settings over the default settings file kanpan ships."""
    return layer_over_default_settings(mngr_ctx.get_plugin_config(PLUGIN_NAME, KanpanPluginConfig))
