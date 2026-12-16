import json
from pathlib import Path

from imbue.minds.desktop_client.api_models import SavedShareLink
from imbue.minds.desktop_client.saved_share_links import SAVED_SHARE_LINKS_FILENAME
from imbue.minds.desktop_client.saved_share_links import SavedShareLinkStore


def test_links_a_newer_build_wrote_with_fields_this_build_does_not_know_are_still_read(tmp_path: Path) -> None:
    path = tmp_path / SAVED_SHARE_LINKS_FILENAME
    path.write_text(
        json.dumps(
            {
                "links": {
                    "agent-a": {"url": "https://m.relay.example/", "service_labels": {}, "added_later": 1},
                },
                "added_later_too": True,
            }
        )
    )

    assert SavedShareLinkStore(path=path).read("agent-a") == SavedShareLink(url="https://m.relay.example/")


def test_an_unreadable_file_reads_as_no_links_and_the_next_write_replaces_it(tmp_path: Path) -> None:
    path = tmp_path / SAVED_SHARE_LINKS_FILENAME
    path.write_text("{not json")
    store = SavedShareLinkStore(path=path)
    link = SavedShareLink(url="https://m.relay.example/", service_labels={"system_interface": "shell-r4nd"})

    assert store.read("agent-a") is None
    store.write("agent-a", link)

    assert SavedShareLinkStore(path=path).read("agent-a") == link
