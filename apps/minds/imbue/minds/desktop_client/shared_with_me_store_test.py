import json
import threading
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any

from pydantic import PrivateAttr

from imbue.minds.desktop_client.account_documents.store import ACCOUNT_DOCUMENTS_DIRNAME
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SHARED_TEST_HOST_ID
from imbue.minds.desktop_client.conftest import SHARED_TEST_WORKSPACE_ID
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_shared_share
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.conftest import matches_of_shares
from imbue.minds.desktop_client.conftest import seed_shared_with_me_entry
from imbue.minds.desktop_client.conftest import seed_shared_with_me_listing
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeShareCliInfo
from imbue.minds.desktop_client.share_targets import WHOLE_MACHINE_SERVICE
from imbue.minds.desktop_client.shared_with_me_store import SHARED_WITH_ME_DOCUMENT_KIND
from imbue.minds.desktop_client.shared_with_me_store import SHARED_WITH_ME_STALE_AFTER
from imbue.minds.desktop_client.shared_with_me_store import SharedAccessVerdict
from imbue.minds.desktop_client.shared_with_me_store import SharedEntryKind
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeCache
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeEntry
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.shared_with_me_store import entry_from_metadata
from imbue.minds.desktop_client.shared_with_me_store import is_refresh_needed
from imbue.minds.desktop_client.shared_with_me_store import merge_shared_rows
from imbue.minds.desktop_client.shared_with_me_store import normalize_manual_link
from imbue.minds.desktop_client.shared_with_me_store import shared_workspace_ui_entry

_USER_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_EMAIL = "bob@acme.example"
_NOW = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
_PASTED_LINK = "https://shell-9.other.us1.shares.example/"
_PASTED_KEY = "c" * 40


def _cache(*shares: SharedWithMeShareCliInfo, version: int = 1, fetched_at: datetime = _NOW) -> SharedWithMeCache:
    return SharedWithMeCache(
        matches=matches_of_shares(shares, version=version), fetched_at=fetched_at, shares=tuple(shares)
    )


def _store_with_listing(
    data_dir: Path, *shares: SharedWithMeShareCliInfo
) -> tuple[FakeImbueCloudCli, SharedWithMeStore]:
    """A store over ``data_dir`` whose fake connector lists ``shares`` (cursor ``c1``) for the test account."""
    cli = make_fake_imbue_cloud_cli()
    seed_shared_with_me_listing(cli, _EMAIL, *shares)
    return cli, make_shared_with_me_store_for_test(data_dir, cli)


# Pure helpers


def test_normalize_manual_link_keeps_only_an_https_origin() -> None:
    assert normalize_manual_link(" https://Shell-1.abc.def.us1.shares.example/some/path?q=1 ") == (
        "https://shell-1.abc.def.us1.shares.example/"
    )
    assert normalize_manual_link("https://host.example:8443/x") == "https://host.example:8443/"
    assert normalize_manual_link("http://host.example/") is None
    assert normalize_manual_link("https://user:pw@host.example/") is None
    assert normalize_manual_link("https://host.example:abc/") is None
    assert normalize_manual_link("https://host.example:99999/") is None
    assert normalize_manual_link("https://[::1]/") is None
    assert normalize_manual_link("not a link") is None
    assert normalize_manual_link("") is None


def test_entry_from_metadata_reads_what_every_client_writes_and_rejects_garbage() -> None:
    expected = SharedWithMeEntry(
        kind=SharedEntryKind.MANUAL,
        link="https://x.example/",
        last_verdict=SharedAccessVerdict.REFUSED,
        last_verdict_at=_NOW,
        label="Pasted",
    )
    written = {"kind": "manual", "link": "https://x.example/", "last_verdict": "refused", "label": "Pasted"}
    # A desktop from before the page wrote the entries stamped an offset; the page stamps a Z.
    assert entry_from_metadata({**written, "last_verdict_at": "2026-11-04T12:00:00+00:00"}) == expected
    assert entry_from_metadata({**written, "last_verdict_at": "2026-11-04T12:00:00.000Z"}) == expected
    assert entry_from_metadata({"kind": "listed", "link": "https://x.example/"}) is not None
    assert entry_from_metadata({"kind": "nonsense"}) is None
    assert entry_from_metadata({"last_verdict": "maybe"}) is None


def test_is_refresh_needed_on_absence_match_set_change_and_staleness_only() -> None:
    share = make_shared_share(SHARED_TEST_HOST_ID)
    cache = _cache(share, version=1, fetched_at=_NOW)
    same = matches_of_shares([share], version=1)
    moved = matches_of_shares([share], version=2)
    assert is_refresh_needed(None, same, _NOW) is True
    assert is_refresh_needed(cache, moved, _NOW) is True
    assert is_refresh_needed(cache, (), _NOW) is True
    assert is_refresh_needed(cache, same, _NOW) is False
    assert is_refresh_needed(cache, None, _NOW) is False
    assert is_refresh_needed(cache, same, _NOW + SHARED_WITH_ME_STALE_AFTER) is True


def test_merge_shared_rows_joins_verdicts_and_folds_pasted_links_under_listed_domains() -> None:
    share = make_shared_share(
        SHARED_TEST_HOST_ID, workspace_id=SHARED_TEST_WORKSPACE_ID, app_labels={"notes": "notes-7f2k"}
    )
    entries = {
        SHARED_TEST_WORKSPACE_ID: SharedWithMeEntry(
            kind=SharedEntryKind.LISTED,
            link=share.targets[0].link or "",
            last_verdict=SharedAccessVerdict.ADMITTED,
            last_verdict_at=_NOW,
            label="",
        ),
        "d" * 40: SharedWithMeEntry(
            kind=SharedEntryKind.MANUAL,
            link=f"https://notes-7f2k.{share.workspace_domain}/",
            last_verdict=None,
            last_verdict_at=None,
            label="dup",
        ),
        _PASTED_KEY: SharedWithMeEntry(
            kind=SharedEntryKind.MANUAL,
            link="https://shell-9.other.us1.shares.example/",
            last_verdict=SharedAccessVerdict.OFFLINE,
            last_verdict_at=_NOW,
            label="Elsewhere",
        ),
    }

    rows = merge_shared_rows(_cache(share), entries)

    assert [(row.share_key, row.is_manual, row.verdict) for row in rows] == [
        (SHARED_TEST_WORKSPACE_ID, False, SharedAccessVerdict.ADMITTED),
        (_PASTED_KEY, True, SharedAccessVerdict.OFFLINE),
    ]
    assert rows[0].shell_link == share.targets[0].link
    assert rows[1].workspace_domain == "shell-9.other.us1.shares.example"
    assert rows[1].workspace_name == "Elsewhere"
    assert rows[1].targets[0].app == WHOLE_MACHINE_SERVICE


def test_shared_workspace_ui_entry_lists_the_row_under_the_recipient_and_not_owned() -> None:
    share = make_shared_share(
        SHARED_TEST_HOST_ID,
        workspace_id=SHARED_TEST_WORKSPACE_ID,
        app_labels={"notes": "notes-7f2k", "crm": "crm-2b8x"},
        granted_apps={"notes"},
    )
    (row,) = merge_shared_rows(_cache(share), {})

    entry = shared_workspace_ui_entry(row, _USER_ID, _EMAIL)

    assert entry.id == SHARED_TEST_WORKSPACE_ID
    assert entry.name == "Alpha"
    assert entry.is_owned is False
    assert entry.account_user_id == _USER_ID
    assert entry.account == _EMAIL
    assert entry.share is not None
    assert entry.share.owner.email == "owner@acme.example"
    assert entry.share.status == "invited"
    assert entry.share.targets[0].link == share.targets[0].link
    assert [(target.app, target.is_granted_as_app) for target in entry.share.targets] == [
        (WHOLE_MACHINE_SERVICE, False),
        ("notes", True),
        ("crm", False),
    ]
    assert entry.share.verdict is None


# The store


def test_refresh_fetches_through_the_cli_and_persists_the_cache_across_instances(tmp_path: Path) -> None:
    cli, store = _store_with_listing(tmp_path, make_shared_share(SHARED_TEST_HOST_ID))
    changes: list[bool] = []
    store.on_change = lambda: changes.append(True)

    assert store.refresh(_USER_ID, _EMAIL, _NOW) is True

    assert changes == [True]
    reopened = make_shared_with_me_store_for_test(tmp_path, cli)
    cache = reopened.read_cache(_USER_ID)
    assert cache is not None and [match.version for match in cache.matches] == [1]
    assert [row.host_id for row in reopened.list_rows(_USER_ID)] == [SHARED_TEST_HOST_ID]
    assert reopened.listed_share_coordinates() == frozenset({SHARED_TEST_HOST_ID})


def test_refresh_if_needed_skips_an_unchanged_match_set_and_keeps_the_cache_on_a_failed_fetch(
    tmp_path: Path,
) -> None:
    share = make_shared_share(SHARED_TEST_HOST_ID)
    cli, store = _store_with_listing(tmp_path, share)
    same = matches_of_shares([share], version=1)
    moved = matches_of_shares([share], version=2)

    assert store.refresh_if_needed(_USER_ID, _EMAIL, same, False, _NOW) is True
    assert store.refresh_if_needed(_USER_ID, _EMAIL, same, False, _NOW) is False
    assert store.refresh_if_needed(_USER_ID, _EMAIL, None, False, _NOW) is False
    assert store.refresh_if_needed(_USER_ID, _EMAIL, same, True, _NOW) is True
    assert cli.shared_with_me_fetch_count == 2

    cli.is_shared_with_me_failing = True
    assert store.refresh_if_needed(_USER_ID, _EMAIL, moved, False, _NOW) is False
    cache = store.read_cache(_USER_ID)
    assert cache is not None and cache.matches == same
    assert store.refresh_if_needed(_USER_ID, _EMAIL, same, False, _NOW + timedelta(minutes=11)) is False


def test_a_fetch_that_started_before_a_newer_one_landed_does_not_undo_it(tmp_path: Path) -> None:
    cli, store = _store_with_listing(tmp_path, make_shared_share(SHARED_TEST_HOST_ID, status="invited"))
    assert store.refresh(_USER_ID, _EMAIL, _NOW) is True
    seed_shared_with_me_listing(cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, status="accepted"), version=2)
    assert store.refresh(_USER_ID, _EMAIL, _NOW + timedelta(seconds=2)) is True

    # The listing has moved back on the fake: a fetch stamped before the newer one keeps the newer rows.
    seed_shared_with_me_listing(cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, status="invited"))
    assert store.refresh(_USER_ID, _EMAIL, _NOW + timedelta(seconds=1)) is True

    cache = store.read_cache(_USER_ID)
    assert cache is not None and cache.matches[0].version == 2 and cache.shares[0].status == "accepted"


def test_a_connector_without_the_listing_is_cached_as_an_empty_listing(tmp_path: Path) -> None:
    # Spec section 7: against an old connector the feature is absent, not
    # failing, so the pass stops asking until the staleness window.
    cli, store = _store_with_listing(tmp_path, make_shared_share(SHARED_TEST_HOST_ID))
    cli.is_shared_with_me_unavailable = True

    assert store.refresh_if_needed(_USER_ID, _EMAIL, None, False, _NOW) is True
    assert store.list_rows(_USER_ID) == []
    assert store.refresh_if_needed(_USER_ID, _EMAIL, None, False, _NOW + timedelta(minutes=5)) is False
    assert store.refresh_if_needed(_USER_ID, _EMAIL, None, False, _NOW + SHARED_WITH_ME_STALE_AFTER) is True
    assert cli.shared_with_me_fetch_count == 2


def _pasted_entry(label: str = "Elsewhere") -> dict[str, object]:
    return {"kind": "manual", "link": _PASTED_LINK, "last_verdict": None, "last_verdict_at": None, "label": label}


def test_verdicts_and_pasted_links_are_pulled_from_the_account_documents_into_the_rows(tmp_path: Path) -> None:
    cli, store = _store_with_listing(
        tmp_path, make_shared_share(SHARED_TEST_HOST_ID, workspace_id=SHARED_TEST_WORKSPACE_ID)
    )
    store.refresh(_USER_ID, _EMAIL, _NOW)
    changes: list[bool] = []
    store.on_change = lambda: changes.append(True)
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        SHARED_TEST_WORKSPACE_ID,
        {"kind": "listed", "link": "", "last_verdict": "refused", "last_verdict_at": _NOW.isoformat(), "label": ""},
    )
    seed_shared_with_me_entry(cli, _EMAIL, _PASTED_KEY, _pasted_entry())

    store.sync_documents(_USER_ID, _EMAIL)

    listed, pasted = store.list_rows(_USER_ID)
    assert (listed.share_key, listed.verdict, listed.verdict_at) == (
        SHARED_TEST_WORKSPACE_ID,
        SharedAccessVerdict.REFUSED,
        _NOW,
    )
    assert (pasted.share_key, pasted.is_manual, pasted.workspace_name) == (_PASTED_KEY, True, "Elsewhere")
    assert pasted.workspace_domain == "shell-9.other.us1.shares.example"
    assert changes == [True]

    # A pull that finds nothing new wakes nobody, and one that finds a cleared verdict or a removed link does.
    store.sync_documents(_USER_ID, _EMAIL)
    assert changes == [True]
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        SHARED_TEST_WORKSPACE_ID,
        {"kind": "listed", "link": "", "last_verdict": None, "last_verdict_at": None, "label": ""},
    )
    cli.sync_documents_by_email[_EMAIL][SHARED_WITH_ME_DOCUMENT_KIND][_PASTED_KEY]["state"] = "deleted"
    store.sync_documents(_USER_ID, _EMAIL)
    (only,) = store.list_rows(_USER_ID)
    assert (only.share_key, only.verdict) == (SHARED_TEST_WORKSPACE_ID, None)
    assert changes == [True, True]


class _FirstPullHeldCli(FakeImbueCloudCli):
    """A fake whose first pull holds what it read until released, as a slow round trip to the connector does."""

    _is_first_pull_read: threading.Event = PrivateAttr(default_factory=threading.Event)
    _is_first_pull_released: threading.Event = PrivateAttr(default_factory=threading.Event)

    @property
    def is_first_pull_read(self) -> threading.Event:
        return self._is_first_pull_read

    @property
    def is_first_pull_released(self) -> threading.Event:
        return self._is_first_pull_released

    def sync_documents_pull(self, account: str, kind: str) -> list[dict[str, Any]]:
        documents = super().sync_documents_pull(account, kind)
        if not self._is_first_pull_read.is_set():
            self._is_first_pull_read.set()
            self._is_first_pull_released.wait(timeout=30.0)
        return documents


def test_a_pull_that_read_before_a_page_wrote_does_not_undo_the_read_after_the_write(tmp_path: Path) -> None:
    cli = _FirstPullHeldCli(connector_url=FAKE_CONNECTOR_URL)
    store = make_shared_with_me_store_for_test(tmp_path, cli)
    pass_sync = threading.Thread(target=store.sync_documents, args=(_USER_ID, _EMAIL))
    pass_sync.start()
    assert cli.is_first_pull_read.wait(timeout=30.0)

    # The page writes a link at the connector and asks for a read, while the pass holds what it read before.
    seed_shared_with_me_entry(cli, _EMAIL, _PASTED_KEY, _pasted_entry())
    read_after_write = threading.Thread(target=store.sync_documents, args=(_USER_ID, _EMAIL))
    read_after_write.start()
    # Long enough for a read that did not wait for the pass to apply ahead of it.
    read_after_write.join(timeout=0.2)
    cli.is_first_pull_released.set()
    for thread in (pass_sync, read_after_write):
        thread.join(timeout=30.0)

    assert [row.share_key for row in store.list_rows(_USER_ID)] == [_PASTED_KEY]


def test_an_entry_an_older_build_left_unpushed_still_reaches_the_connector(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    replica = tmp_path / ACCOUNT_DOCUMENTS_DIRNAME / SHARED_WITH_ME_DOCUMENT_KIND / f"{_USER_ID}.json"
    replica.parent.mkdir(parents=True)
    unpushed = {"doc_id": _PASTED_KEY, "metadata": _pasted_entry(), "revision": 0, "is_dirty": True}
    replica.write_text(json.dumps({"documents": [unpushed]}))
    store = make_shared_with_me_store_for_test(tmp_path, cli)

    store.sync_documents(_USER_ID, _EMAIL)

    pushed = cli.sync_documents_by_email[_EMAIL][SHARED_WITH_ME_DOCUMENT_KIND][_PASTED_KEY]
    assert (pushed["metadata"], pushed["state"], pushed["revision"]) == (_pasted_entry(), "active", 1)
    # The entries have no encrypted part, and a push names none.
    assert "encrypted_payload" not in pushed
    assert not any(record.is_dirty for record in store.documents.list_records(_USER_ID))
    assert [row.share_key for row in store.list_rows(_USER_ID)] == [_PASTED_KEY]


def test_a_pasted_link_names_its_recipient_before_any_listing_was_cached(tmp_path: Path) -> None:
    """An account whose every fetch failed has no cache file, yet its pasted links' windows are its own."""
    cli = make_fake_imbue_cloud_cli()
    store = make_shared_with_me_store_for_test(tmp_path, cli)
    seed_shared_with_me_entry(cli, _EMAIL, _PASTED_KEY, _pasted_entry())

    store.sync_documents(_USER_ID, _EMAIL)

    assert store.list_cached_user_ids() == []
    assert store.recipient_account_id_of(_PASTED_KEY) == _USER_ID
    assert store.recipient_account_id_of(f"shared-{_PASTED_KEY}") == _USER_ID
    assert store.recipient_account_id_of("agent-unknown") is None


def test_a_listing_reads_as_read_only_once_a_fetch_has_landed(tmp_path: Path) -> None:
    cli, store = _store_with_listing(tmp_path)
    assert store.is_listing_read(_USER_ID) is False

    cli.is_shared_with_me_failing = True
    assert store.refresh(_USER_ID, _EMAIL, _NOW) is False
    assert store.is_listing_read(_USER_ID) is False

    cli.is_shared_with_me_failing = False
    assert store.refresh(_USER_ID, _EMAIL, _NOW) is True
    # An account with nothing shared with it has a listing all the same: an empty one.
    assert store.list_rows(_USER_ID) == []
    assert store.is_listing_read(_USER_ID) is True
    assert make_shared_with_me_store_for_test(tmp_path, cli).is_listing_read(_USER_ID) is True

    store.forget_account(_USER_ID)
    assert store.is_listing_read(_USER_ID) is False


def test_a_store_that_fetches_nothing_has_no_listing_to_wait_for(tmp_path: Path) -> None:
    store = make_shared_with_me_store_for_test(tmp_path, None)

    assert store.read_cache(_USER_ID) is None
    assert store.is_listing_read(_USER_ID) is True


def test_forget_account_drops_the_cache_file(tmp_path: Path) -> None:
    _cli, store = _store_with_listing(tmp_path, make_shared_share(SHARED_TEST_HOST_ID))
    store.refresh(_USER_ID, _EMAIL, _NOW)

    store.forget_account(_USER_ID)

    assert store.read_cache(_USER_ID) is None
    assert store.list_cached_user_ids() == []
