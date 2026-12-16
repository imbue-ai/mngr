"""The share link this computer last saw each workspace's share confirmed at, kept across launches.

The share panel draws a workspace's link and its QR code from this while the read that says where the
share stands is still out, so a panel opened right after a launch shows the link at once. It is a cache
the panel writes: from each read Imbue Cloud confirmed, a published share's link replaces the kept one
and an unpublished share's clears it. It holds the share's address and each app's link label, and
nothing about who the share admits.

One atomically-written JSON file, read into memory on first use and served from memory after, behind a
lock. A file that cannot be read is treated as empty: losing the cache costs only the wait it saves.
"""

import threading
from pathlib import Path

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.api_models import SavedShareLink
from imbue.minds.errors import SavedShareLinkStoreError
from imbue.mngr.utils.file_utils import atomic_write

SAVED_SHARE_LINKS_FILENAME = "saved_share_links.json"


class _SavedShareLinksFile(FrozenModel):
    """The file's contents: the kept link per workspace."""

    # A file written by a newer build must stay readable after a downgrade; SavedShareLink ignores its extras too.
    model_config = ConfigDict(extra="ignore")

    links: dict[str, SavedShareLink] = Field(
        default_factory=dict, description="The kept link per workspace, by the id the share panel knows it by"
    )


class SavedShareLinkStore(MutableModel):
    """On-disk record of each workspace's last confirmed share link, read through an in-memory copy."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    path: Path = Field(frozen=True, description="The JSON file holding every workspace's kept link")

    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # None until the file has been read once; loaded lazily so a store can be built before its directory exists.
    _links_by_workspace: dict[str, SavedShareLink] | None = PrivateAttr(default=None)

    def _links_locked(self) -> dict[str, SavedShareLink]:
        """The in-memory links, read from the file on first use. Must hold ``self._lock``."""
        if self._links_by_workspace is None:
            self._links_by_workspace = self._read_from_disk()
        return self._links_by_workspace

    def _read_from_disk(self) -> dict[str, SavedShareLink]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as e:
            logger.warning("Could not read the saved share links {}: {}", self.path, e)
            return {}
        try:
            return dict(_SavedShareLinksFile.model_validate_json(raw).links)
        except ValueError as e:
            logger.warning("The saved share links {} are not valid; ignoring them: {}", self.path, e)
            return {}

    def read(self, workspace_id: str) -> SavedShareLink | None:
        """The link kept for one workspace; None when none is kept."""
        with self._lock:
            return self._links_locked().get(workspace_id)

    def write(self, workspace_id: str, link: SavedShareLink | None) -> None:
        """Keep ``link`` for one workspace, or forget the kept one when None.

        Raises :class:`SavedShareLinkStoreError` when the file cannot be written.
        """
        with self._lock:
            links = dict(self._links_locked())
            if link is None:
                if links.pop(workspace_id, None) is None:
                    return
            elif links.get(workspace_id) == link:
                return
            else:
                links[workspace_id] = link
            try:
                atomic_write(self.path, _SavedShareLinksFile(links=links).model_dump_json(indent=2))
            except OSError as e:
                raise SavedShareLinkStoreError(f"Could not write the saved share links {self.path}: {e}") from e
            self._links_by_workspace = links
