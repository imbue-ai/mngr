import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from tenacity import Retrying
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import wait_none

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessError
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import FIELD_CI
from imbue.mngr_kanpan.data_source import FIELD_CONFLICTS
from imbue.mngr_kanpan.data_source import FIELD_PR
from imbue.mngr_kanpan.data_source import FIELD_UNRESOLVED
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_sources.github import AdditionalPrReference
from imbue.mngr_kanpan.data_sources.github import CiField
from imbue.mngr_kanpan.data_sources.github import CiStatus
from imbue.mngr_kanpan.data_sources.github import ConflictsField
from imbue.mngr_kanpan.data_sources.github import CreatePrUrlField
from imbue.mngr_kanpan.data_sources.github import FetchBoardResult
from imbue.mngr_kanpan.data_sources.github import GitHubBoardFetchError
from imbue.mngr_kanpan.data_sources.github import GitHubDataSource
from imbue.mngr_kanpan.data_sources.github import GitHubDataSourceConfig
from imbue.mngr_kanpan.data_sources.github import PrColorKey
from imbue.mngr_kanpan.data_sources.github import PrFetchFailedField
from imbue.mngr_kanpan.data_sources.github import PrField
from imbue.mngr_kanpan.data_sources.github import PrInfo
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_sources.github import UnresolvedField
from imbue.mngr_kanpan.data_sources.github import _MAX_SEARCH_PAGES
from imbue.mngr_kanpan.data_sources.github import _MAX_SEARCH_QUERY_LENGTH
from imbue.mngr_kanpan.data_sources.github import _PAGE_FETCH_ATTEMPTS
from imbue.mngr_kanpan.data_sources.github import _build_board_graphql
from imbue.mngr_kanpan.data_sources.github import _build_create_pr_url
from imbue.mngr_kanpan.data_sources.github import _build_prs_from_nodes
from imbue.mngr_kanpan.data_sources.github import _build_search_query
from imbue.mngr_kanpan.data_sources.github import _check_unresolved_threads
from imbue.mngr_kanpan.data_sources.github import _get_cached_repo_field
from imbue.mngr_kanpan.data_sources.github import _parse_board_page
from imbue.mngr_kanpan.data_sources.github import _parse_pr_node
from imbue.mngr_kanpan.data_sources.github import _parse_pr_state
from imbue.mngr_kanpan.data_sources.github import _resolve_worktree_branches
from imbue.mngr_kanpan.data_sources.github import _select_branches_within_query_budget
from imbue.mngr_kanpan.data_sources.github import _summarize_failed_response
from imbue.mngr_kanpan.data_sources.github import fetch_board
from imbue.mngr_kanpan.data_sources.github import pr_color_key
from imbue.mngr_kanpan.data_sources.repo_paths import RepoPathField
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.sections import arrange_board_entries
from imbue.mngr_kanpan.sections import default_board_sections
from imbue.mngr_kanpan.testing import EXAMPLE_PR_COLORS
from imbue.mngr_kanpan.testing import make_additional_pr
from imbue.mngr_kanpan.testing import make_agent_details
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_board_snapshot
from imbue.mngr_kanpan.testing import make_mngr_ctx_with_cg
from imbue.mngr_kanpan.testing import make_pr_colors
from imbue.mngr_kanpan.testing import make_pr_field

_ADDITIONAL_PRS_CREATED = datetime(2028, 1, 1, 0, 0, 20, tzinfo=timezone.utc)
_NESTED_REPO = "imbue-ai/default-workspace-template"
_NESTED_REPO_ORIGIN = "git@github.com:imbue-ai/default-workspace-template.git"
_NESTED_REPO_GLOBS = (".external_worktrees/*",)


def _make_pr_node(
    *,
    number: int = 1,
    title: str = "test pr",
    state: str = "OPEN",
    url: str | None = None,
    head_branch: str = "test-branch",
    is_draft: bool = False,
    mergeable: str = "MERGEABLE",
    rollup_state: str | None = "SUCCESS",
    review_threads: list[dict[str, Any]] | None = None,
    pr_comments: list[dict[str, Any]] | None = None,
    repo: str = "org/repo",
) -> dict[str, Any]:
    """Build a PullRequest node matching the shape returned by the kanpan board query."""
    return {
        "number": number,
        "title": title,
        "state": state,
        "url": url or f"https://github.com/{repo}/pull/{number}",
        "headRefName": head_branch,
        "isDraft": is_draft,
        "mergeable": mergeable,
        "statusCheckRollup": None if rollup_state is None else {"state": rollup_state},
        "reviewThreads": {"nodes": review_threads or []},
        "comments": {"nodes": pr_comments or []},
        "repository": {"nameWithOwner": repo},
    }


def _make_board_response(
    *,
    nodes: list[dict[str, Any]] | None = None,
    has_next_page: bool = False,
    end_cursor: str | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> str:
    """Build a JSON-encoded `gh api graphql` response for the kanpan board query."""
    body: dict[str, Any] = {
        "data": {
            "s": {
                "nodes": nodes or [],
                "pageInfo": {"hasNextPage": has_next_page, "endCursor": end_cursor},
            }
        }
    }
    if errors is not None:
        body["errors"] = errors
    return json.dumps(body)


def _make_board_proc(stdout: str, stderr: str = "", returncode: int = 0) -> MagicMock:
    """Mock process carrying the given stdout/stderr."""
    proc = MagicMock()
    proc.read_stdout.return_value = stdout
    proc.read_stderr.return_value = stderr
    proc.returncode = returncode
    return proc


def _make_board_cg(response_json: str, returncode: int = 0) -> MagicMock:
    """Mock ConcurrencyGroup that returns a single proc carrying the given stdout."""
    cg = MagicMock()
    cg.run_process_in_background.return_value = _make_board_proc(response_json, returncode=returncode)
    return cg


def _make_paginated_board_cg(*procs: MagicMock) -> MagicMock:
    """Mock ConcurrencyGroup that returns the given procs across successive page requests."""
    cg = MagicMock()
    cg.run_process_in_background.side_effect = list(procs)
    return cg


def _no_wait_page_retrying() -> Retrying:
    """The production per-page retry policy but with the backoff removed, so retry
    behavior can be exercised in tests without real sleeps.
    """
    return Retrying(
        retry=retry_if_exception_type(GitHubBoardFetchError),
        stop=stop_after_attempt(_PAGE_FETCH_ATTEMPTS),
        wait=wait_none(),
        reraise=True,
    )


def _make_thread(*, resolved: bool = False, last_author: str | None = None) -> dict[str, Any]:
    """Build a reviewThreads node for `_check_unresolved_threads` tests."""
    node: dict[str, Any] = {"isResolved": resolved}
    if last_author is not None:
        node["comments"] = {"nodes": [{"author": {"login": last_author}}]}
    return node


def test_github_data_source_columns_default() -> None:
    ds = GitHubDataSource()
    cols = ds.columns
    assert "pr" in cols
    assert "ci" in cols
    assert "conflicts" in cols
    assert "unresolved" in cols


def test_github_data_source_columns_disabled() -> None:
    ds = GitHubDataSource(config=GitHubDataSourceConfig(pr=False, ci=False, conflicts=False, unresolved=False))
    cols = ds.columns
    assert "pr" not in cols
    assert "ci" not in cols
    assert "conflicts" not in cols
    assert "unresolved" not in cols


def test_github_data_source_field_types_disabled() -> None:
    ds = GitHubDataSource(config=GitHubDataSourceConfig(pr=False, ci=False))
    types = ds.field_types
    assert "pr" not in types
    assert "ci" not in types


def test_get_cached_repo_field_found() -> None:
    agent_id = AgentId.generate()
    repo_field = RepoPathField(path="org/repo", created=datetime(2028, 1, 1, 0, 0, 1, tzinfo=timezone.utc))
    cached: dict[AgentId, dict[str, FieldValue]] = {agent_id: {"repo_path": repo_field}}
    assert _get_cached_repo_field(cached, agent_id) == repo_field


def test_get_cached_repo_field_not_found() -> None:
    assert _get_cached_repo_field({}, AgentId.generate()) is None


def test_get_cached_repo_field_wrong_type() -> None:
    agent_id = AgentId.generate()
    cached: dict[AgentId, dict[str, FieldValue]] = {
        agent_id: {"repo_path": make_pr_field(created=datetime(2028, 1, 1, 0, 0, 2, tzinfo=timezone.utc))},
    }
    assert _get_cached_repo_field(cached, agent_id) is None


def test_build_create_pr_url() -> None:
    url = _build_create_pr_url("org/repo", "my-branch")
    assert url == "https://github.com/org/repo/compare/my-branch?expand=1"


def test_parse_pr_state_open() -> None:
    assert _parse_pr_state("OPEN") == PrState.OPEN


def test_parse_pr_state_closed() -> None:
    assert _parse_pr_state("CLOSED") == PrState.CLOSED


def test_parse_pr_state_merged() -> None:
    assert _parse_pr_state("MERGED") == PrState.MERGED


def test_parse_pr_state_lowercase() -> None:
    assert _parse_pr_state("open") == PrState.OPEN
    assert _parse_pr_state("closed") == PrState.CLOSED
    assert _parse_pr_state("merged") == PrState.MERGED


def test_parse_pr_state_unknown_defaults_to_open() -> None:
    assert _parse_pr_state("DRAFT") == PrState.OPEN


def test_from_rollup_state_none() -> None:
    assert CiStatus.from_rollup_state(None) == CiStatus.UNKNOWN


def test_from_rollup_state_success() -> None:
    assert CiStatus.from_rollup_state("SUCCESS") == CiStatus.SUCCESS


def test_from_rollup_state_failure() -> None:
    assert CiStatus.from_rollup_state("FAILURE") == CiStatus.FAILURE


def test_from_rollup_state_pending() -> None:
    assert CiStatus.from_rollup_state("PENDING") == CiStatus.PENDING


def test_from_rollup_state_unrecognized_is_unknown() -> None:
    # Future-proofing: any new enum value we don't know about should
    # render as UNKNOWN rather than crash.
    assert CiStatus.from_rollup_state("EXPECTED") == CiStatus.UNKNOWN


def test_parse_pr_node_minimal() -> None:
    node = _make_pr_node(number=42, head_branch="mngr/foo")
    pr = _parse_pr_node(node, unresolved_ignore_user=None)
    assert pr.number == 42
    assert pr.head_branch == "mngr/foo"
    assert pr.state == PrState.OPEN
    assert pr.check_status == CiStatus.SUCCESS
    assert pr.is_draft is False
    assert pr.has_conflicts is False
    assert pr.has_unresolved is False


def test_parse_pr_node_conflicting() -> None:
    node = _make_pr_node(mergeable="CONFLICTING")
    pr = _parse_pr_node(node, unresolved_ignore_user=None)
    assert pr.has_conflicts is True


def test_parse_pr_node_no_rollup_is_unknown() -> None:
    node = _make_pr_node(rollup_state=None)
    pr = _parse_pr_node(node, unresolved_ignore_user=None)
    assert pr.check_status == CiStatus.UNKNOWN


def test_parse_pr_node_draft_merged() -> None:
    node = _make_pr_node(state="MERGED", is_draft=True, rollup_state=None)
    pr = _parse_pr_node(node, unresolved_ignore_user=None)
    assert pr.state == PrState.MERGED
    assert pr.is_draft is True


def test_check_unresolved_threads_unresolved() -> None:
    node = _make_pr_node(review_threads=[_make_thread(resolved=False)])
    assert _check_unresolved_threads(node, ignore_user=None) is True


def test_check_unresolved_threads_all_resolved() -> None:
    node = _make_pr_node(review_threads=[_make_thread(resolved=True)])
    assert _check_unresolved_threads(node, ignore_user=None) is False


def test_check_unresolved_threads_empty() -> None:
    node = _make_pr_node()
    assert _check_unresolved_threads(node, ignore_user=None) is False


def test_check_unresolved_threads_ignore_user_skips_my_last_reply() -> None:
    node = _make_pr_node(review_threads=[_make_thread(last_author="myuser")])
    assert _check_unresolved_threads(node, ignore_user="myuser") is False


def test_check_unresolved_threads_ignore_user_keeps_other_replies() -> None:
    node = _make_pr_node(review_threads=[_make_thread(last_author="reviewer")])
    assert _check_unresolved_threads(node, ignore_user="myuser") is True


def test_check_unresolved_threads_ignore_user_none_counts_my_reply() -> None:
    node = _make_pr_node(review_threads=[_make_thread(last_author="myuser")])
    assert _check_unresolved_threads(node, ignore_user=None) is True


def test_check_unresolved_threads_empty_comments_counts() -> None:
    thread = {"isResolved": False, "comments": {"nodes": []}}
    node = _make_pr_node(review_threads=[thread])
    assert _check_unresolved_threads(node, ignore_user="myuser") is True


def test_check_unresolved_threads_pr_comment_by_other_flags() -> None:
    node = _make_pr_node(pr_comments=[{"author": {"login": "reviewer"}}])
    assert _check_unresolved_threads(node, ignore_user="myuser") is True


def test_check_unresolved_threads_pr_comment_by_me_not_flagged() -> None:
    node = _make_pr_node(pr_comments=[{"author": {"login": "myuser"}}])
    assert _check_unresolved_threads(node, ignore_user="myuser") is False


def test_check_unresolved_threads_pr_comment_not_checked_without_ignore_user() -> None:
    node = _make_pr_node(pr_comments=[{"author": {"login": "reviewer"}}])
    assert _check_unresolved_threads(node, ignore_user=None) is False


def test_build_board_graphql_includes_repos_and_branches() -> None:
    query = _build_board_graphql([("org/a", "feat-1"), ("org/b", "feat-2"), ("org/a", "feat-3")])
    # repos are deduped and OR'd
    assert "repo:org/a" in query
    assert "repo:org/b" in query
    assert "head:feat-1" in query
    assert "head:feat-2" in query
    assert "head:feat-3" in query
    # author and type filters present
    assert "author:@me" in query
    assert "type:pr" in query
    # response shape we depend on
    assert "statusCheckRollup" in query
    assert "mergeable" in query
    assert "reviewThreads" in query
    assert "nameWithOwner" in query
    # pagination cursor is requested so the caller can fetch further pages
    assert "endCursor" in query


def test_build_board_graphql_without_after_omits_after_clause() -> None:
    query = _build_board_graphql([("org/a", "feat-1")])
    assert "after:" not in query


def test_build_board_graphql_with_after_includes_cursor() -> None:
    query = _build_board_graphql([("org/a", "feat-1")], after="CURSOR_ABC")
    assert "after:" in query
    assert "CURSOR_ABC" in query


def test_parse_board_page_extracts_nodes_and_cursor() -> None:
    response = json.loads(
        _make_board_response(
            nodes=[_make_pr_node(head_branch="b1", repo="org/r")],
            has_next_page=True,
            end_cursor="CURSOR_1",
        )
    )
    page = _parse_board_page(response)
    assert len(page.nodes) == 1
    assert page.has_next_page is True
    assert page.end_cursor == "CURSOR_1"
    assert page.errors == ()


def test_parse_board_page_surfaces_error_messages() -> None:
    response = json.loads(
        _make_board_response(
            nodes=[_make_pr_node(head_branch="b1", repo="org/r")],
            errors=[{"message": "Something went wrong", "type": "INTERNAL"}],
        )
    )
    page = _parse_board_page(response)
    assert any("Something went wrong" in e for e in page.errors)
    # Successful nodes still pass through alongside the errors.
    assert len(page.nodes) == 1


def test_parse_board_page_null_node_skipped() -> None:
    # A null entry in nodes (defensive guard) should not crash the parser.
    response = {
        "data": {
            "s": {
                "nodes": [None, _make_pr_node(head_branch="b1", repo="org/r")],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }
    page = _parse_board_page(response)
    assert len(page.nodes) == 1


def test_build_prs_from_nodes_success() -> None:
    nodes = [
        _make_pr_node(number=1, head_branch="b1", repo="org/r"),
        _make_pr_node(number=2, head_branch="b2", repo="org/r", state="MERGED"),
    ]
    prs = _build_prs_from_nodes(nodes, [("org/r", "b1"), ("org/r", "b2")], unresolved_ignore_user=None)
    assert set(prs.keys()) == {("org/r", "b1"), ("org/r", "b2")}
    assert prs[("org/r", "b1")].number == 1
    assert prs[("org/r", "b2")].state == PrState.MERGED


def test_build_prs_from_nodes_unrequested_pair_skipped() -> None:
    # Defensive: a node whose (repo, branch) we didn't ask about must be ignored.
    nodes = [_make_pr_node(head_branch="other-branch", repo="org/r")]
    prs = _build_prs_from_nodes(nodes, [("org/r", "b1")], unresolved_ignore_user=None)
    assert prs == {}


def test_build_prs_from_nodes_multiple_prs_per_branch_prefers_open() -> None:
    closed = _make_pr_node(number=10, head_branch="b1", state="CLOSED", repo="org/r")
    open_pr = _make_pr_node(number=11, head_branch="b1", state="OPEN", repo="org/r")
    merged = _make_pr_node(number=12, head_branch="b1", state="MERGED", repo="org/r")
    prs = _build_prs_from_nodes([closed, merged, open_pr], [("org/r", "b1")], unresolved_ignore_user=None)
    assert prs[("org/r", "b1")].number == 11


def test_build_prs_from_nodes_dedupes_across_pages() -> None:
    # The same branch can surface on different pages (e.g. closed-then-reopened);
    # the OPEN > MERGED > CLOSED preference must hold across the accumulated set.
    page1_closed = _make_pr_node(number=20, head_branch="b1", state="CLOSED", repo="org/r")
    page2_open = _make_pr_node(number=21, head_branch="b1", state="OPEN", repo="org/r")
    prs = _build_prs_from_nodes([page1_closed, page2_open], [("org/r", "b1")], unresolved_ignore_user=None)
    assert prs[("org/r", "b1")].number == 21


def test_summarize_failed_response_prefers_graphql_error_messages() -> None:
    response = {"data": None, "errors": [{"message": "API rate limit exceeded"}, {"message": "secondary thing"}]}
    assert _summarize_failed_response(response, stderr_excerpt="ignored") == "API rate limit exceeded; secondary thing"


def test_summarize_failed_response_falls_back_to_top_level_message() -> None:
    response = {"message": "You have exceeded a secondary rate limit"}
    assert _summarize_failed_response(response, stderr_excerpt="ignored") == "You have exceeded a secondary rate limit"


def test_summarize_failed_response_falls_back_to_stderr() -> None:
    assert _summarize_failed_response({}, stderr_excerpt="gh: HTTP 502") == "stderr: gh: HTTP 502"


def test_summarize_failed_response_no_information() -> None:
    assert _summarize_failed_response({}, stderr_excerpt="") == "no data returned"


def test_summarize_failed_response_non_dict() -> None:
    # A bare JSON array (or other non-object) still yields a usable reason.
    assert _summarize_failed_response([1, 2, 3], stderr_excerpt="gh: weird") == "stderr: gh: weird"


def test_fetch_board_empty_pairs() -> None:
    cg = MagicMock()
    result = fetch_board(cg, repo_branches=[])
    assert result == FetchBoardResult(prs={})
    cg.run_process_in_background.assert_not_called()


def test_fetch_board_success() -> None:
    response = _make_board_response(nodes=[_make_pr_node(head_branch="b1", repo="org/r", number=42)])
    cg = _make_board_cg(response)
    result = fetch_board(cg, repo_branches=[("org/r", "b1")])
    assert ("org/r", "b1") in result.prs
    assert result.prs[("org/r", "b1")].number == 42
    assert result.errors == ()


def test_fetch_board_launch_error() -> None:
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"),
        returncode=1,
        stdout="",
        stderr="gh: not found",
    )
    result = fetch_board(cg, repo_branches=[("org/r", "b1")])
    assert result.prs == {}
    assert len(result.errors) == 1
    assert "gh api graphql failed" in result.errors[0]


def test_fetch_board_passes_unresolved_ignore_user() -> None:
    # When ignore_user matches the last commenter, the PR is not flagged.
    response = _make_board_response(
        nodes=[
            _make_pr_node(
                head_branch="b1",
                repo="org/r",
                review_threads=[_make_thread(resolved=False, last_author="myuser")],
            )
        ]
    )
    cg = _make_board_cg(response)
    result = fetch_board(cg, repo_branches=[("org/r", "b1")], unresolved_ignore_user="myuser")
    assert result.prs[("org/r", "b1")].has_unresolved is False


def test_fetch_board_paginates_across_pages() -> None:
    """When the first page reports hasNextPage, fetch_board follows the cursor
    and merges PRs from every page into one result.
    """
    page1 = _make_board_proc(
        _make_board_response(
            nodes=[_make_pr_node(head_branch="b1", repo="org/r", number=1)],
            has_next_page=True,
            end_cursor="CURSOR_1",
        )
    )
    page2 = _make_board_proc(
        _make_board_response(
            nodes=[_make_pr_node(head_branch="b2", repo="org/r", number=2)],
            has_next_page=False,
        )
    )
    cg = _make_paginated_board_cg(page1, page2)
    result = fetch_board(cg, repo_branches=[("org/r", "b1"), ("org/r", "b2")])
    assert result.errors == ()
    assert result.prs[("org/r", "b1")].number == 1
    assert result.prs[("org/r", "b2")].number == 2
    # The second request must carry the first page's cursor as `after`.
    assert cg.run_process_in_background.call_count == 2
    second_query = next(a for a in cg.run_process_in_background.call_args_list[1][0][0] if a.startswith("query="))
    assert "CURSOR_1" in second_query


def test_fetch_board_keeps_earlier_pages_when_later_page_permanently_fails() -> None:
    """A transport failure on page 2 must not discard page 1: the PRs already
    fetched are kept and an error is surfaced. Page 1 is never re-fetched.
    """
    page1 = _make_board_proc(
        _make_board_response(
            nodes=[_make_pr_node(head_branch="b1", repo="org/r", number=1)],
            has_next_page=True,
            end_cursor="CURSOR_1",
        )
    )
    # Page 2 returns an HTTP-403 secondary-rate-limit body on every attempt. It
    # is valid JSON but carries no `data.s` search result, so it is retried and,
    # on exhaustion, surfaced as an error rather than silently dropped.
    rate_limited_body = json.dumps(
        {"message": "You have exceeded a secondary rate limit", "documentation_url": "https://docs.github.com"}
    )
    bad = _make_board_proc(rate_limited_body, stderr="gh: HTTP 403")
    cg = _make_paginated_board_cg(page1, bad, bad, bad)
    result = fetch_board(cg, repo_branches=[("org/r", "b1"), ("org/r", "b2")], page_retrying=_no_wait_page_retrying())
    assert result.prs[("org/r", "b1")].number == 1
    assert any("failed after" in e for e in result.errors)
    assert any("secondary rate limit" in e for e in result.errors)


def test_fetch_board_retries_transient_page_then_succeeds() -> None:
    """A page whose first attempt returns no parseable JSON body is retried, and
    the retry's result is used -- no error surfaces when the retry succeeds.
    """
    bad = _make_board_proc("", stderr="temporary failure")
    good = _make_board_proc(
        _make_board_response(nodes=[_make_pr_node(head_branch="b1", repo="org/r", number=7)], has_next_page=False)
    )
    cg = _make_paginated_board_cg(bad, good)
    result = fetch_board(cg, repo_branches=[("org/r", "b1")], page_retrying=_no_wait_page_retrying())
    assert result.errors == ()
    assert result.prs[("org/r", "b1")].number == 7


def test_fetch_board_page_limit_surfaces_error() -> None:
    """If GitHub keeps reporting hasNextPage past the page cap (its ~1000-result
    ceiling), surface an explicit error rather than silently dropping data.
    """
    procs = [
        _make_board_proc(
            _make_board_response(
                nodes=[_make_pr_node(head_branch=f"b{page_index}", repo="org/r", number=page_index)],
                has_next_page=True,
                end_cursor=f"CURSOR_{page_index}",
            )
        )
        for page_index in range(_MAX_SEARCH_PAGES)
    ]
    cg = _make_paginated_board_cg(*procs)
    result = fetch_board(cg, repo_branches=[("org/r", f"b{i}") for i in range(_MAX_SEARCH_PAGES)])
    assert cg.run_process_in_background.call_count == _MAX_SEARCH_PAGES
    assert any("too many matching PRs" in e for e in result.errors)


def test_compute_no_agents() -> None:
    ds = GitHubDataSource()
    cg = MagicMock()
    ctx = make_mngr_ctx_with_cg(cg)
    fields, errors = ds.compute(agents=(), cached_fields={}, mngr_ctx=ctx)
    assert fields == {}
    assert errors == []


def test_compute_agents_without_repo() -> None:
    ds = GitHubDataSource()
    cg = MagicMock()
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="mngr/test", labels={})
    fields, errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    assert fields == {}
    assert errors == []


def test_compute_mixed_agents_with_and_without_repo() -> None:
    """Agents lacking a repo (no labels, no cache) must not crash compute()
    even when other agents in the same call have a repo.
    """
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    response = _make_board_response(nodes=[_make_pr_node(head_branch="branch-1", repo="org/repo")])
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent_with = make_agent_details(
        name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"}
    )
    agent_without = make_agent_details(name="a2", initial_branch="branch-2", labels={})
    fields, _errors = ds.compute(agents=(agent_with, agent_without), cached_fields={}, mngr_ctx=ctx)
    assert agent_with.id in fields
    assert agent_without.id not in fields


def test_compute_pr_found_populates_all_fields() -> None:
    ds = GitHubDataSource()
    response = _make_board_response(
        nodes=[
            _make_pr_node(
                head_branch="branch-1",
                repo="org/repo",
                number=7,
                mergeable="CONFLICTING",
                review_threads=[_make_thread(resolved=False)],
            )
        ]
    )
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    fields, _errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    af = fields[agent.id]
    assert FIELD_PR in af and FIELD_CI in af and FIELD_CONFLICTS in af and FIELD_UNRESOLVED in af
    assert isinstance(af[FIELD_CONFLICTS], ConflictsField) and af[FIELD_CONFLICTS].has_conflicts is True  # ty: ignore[missing-attribute]
    assert isinstance(af[FIELD_UNRESOLVED], UnresolvedField) and af[FIELD_UNRESOLVED].has_unresolved is True  # ty: ignore[missing-attribute]


def test_compute_no_pr_for_branch_generates_create_url() -> None:
    """When the fetch succeeds but no PR matches, emit a CreatePrUrlField."""
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    cg = _make_board_cg(_make_board_response(nodes=[]))
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(
        name="a1", initial_branch="no-pr-branch", labels={"remote": "git@github.com:org/repo.git"}
    )
    fields, _errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, CreatePrUrlField)
    assert "no-pr-branch" in pr_field.url


def test_compute_pr_fetch_error_adds_error() -> None:
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"), returncode=1, stdout="", stderr="boom"
    )
    ctx = make_mngr_ctx_with_cg(cg)
    fields, errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    assert len(errors) > 0
    # No cache to fall back to -- emit the fetch-failed sentinel.
    pr_field = fields[agent.id].get(FIELD_PR)
    assert isinstance(pr_field, PrFetchFailedField)
    assert pr_field.repo == "org/repo"


def test_compute_pr_fetch_failed_with_cached_pr_uses_cache() -> None:
    """Fetch fails but a cached PrField exists for the same branch -- silently
    fall back to the cached field.
    """
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    cached_pr = make_pr_field(
        number=42, head_branch="branch-1", created=datetime(2028, 1, 1, 0, 0, 13, tzinfo=timezone.utc)
    )
    cached_ci = CiField(status=CiStatus.SUCCESS, created=datetime(2028, 1, 1, 0, 0, 14, tzinfo=timezone.utc))
    cached: dict[AgentId, dict[str, FieldValue]] = {
        agent.id: {FIELD_PR: cached_pr, FIELD_CI: cached_ci},
    }
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"), returncode=1, stdout="", stderr="boom"
    )
    ctx = make_mngr_ctx_with_cg(cg)
    fields, _errors = ds.compute(agents=(agent,), cached_fields=cached, mngr_ctx=ctx)
    assert fields[agent.id].get(FIELD_PR) == cached_pr
    assert fields[agent.id].get(FIELD_CI) == cached_ci


def test_compute_pr_fetch_failed_with_cached_pr_for_different_branch_emits_fetch_failed_field() -> None:
    """Cache must NOT be reused when its head_branch doesn't match the agent's
    current branch -- otherwise we'd misattribute the old PR to the new branch.
    """
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    agent = make_agent_details(name="a1", initial_branch="branch-2", labels={"remote": "git@github.com:org/repo.git"})
    stale_cached_pr = make_pr_field(
        number=42, head_branch="branch-1", created=datetime(2028, 1, 1, 0, 0, 15, tzinfo=timezone.utc)
    )
    cached_ci = CiField(status=CiStatus.SUCCESS, created=datetime(2028, 1, 1, 0, 0, 16, tzinfo=timezone.utc))
    cached: dict[AgentId, dict[str, FieldValue]] = {
        agent.id: {FIELD_PR: stale_cached_pr, FIELD_CI: cached_ci},
    }
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"), returncode=1, stdout="", stderr="boom"
    )
    ctx = make_mngr_ctx_with_cg(cg)
    fields, _errors = ds.compute(agents=(agent,), cached_fields=cached, mngr_ctx=ctx)
    pr_field = fields[agent.id].get(FIELD_PR)
    assert isinstance(pr_field, PrFetchFailedField)
    assert pr_field.repo == "org/repo"
    assert FIELD_CI not in fields[agent.id]


def test_compute_conflicts_and_unresolved_not_emitted_for_closed_prs() -> None:
    """Closed/merged PRs shouldn't render conflict / unresolved columns."""
    ds = GitHubDataSource()
    response = _make_board_response(nodes=[_make_pr_node(head_branch="branch-1", repo="org/repo", state="MERGED")])
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    fields, _errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    af = fields[agent.id]
    assert FIELD_PR in af and FIELD_CI in af
    assert FIELD_CONFLICTS not in af
    assert FIELD_UNRESOLVED not in af


def test_compute_falls_back_to_cached_repo_path_when_labels_lack_remote() -> None:
    """Labels don't carry a remote: fall back to the cached repo_path and let
    the derived PR/CI fields inherit the cached field's `created`.
    """
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    response = _make_board_response(nodes=[_make_pr_node(head_branch="branch-1", repo="org/repo")])
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={})
    cached_created = datetime(2028, 1, 1, 0, 0, 17, tzinfo=timezone.utc) - timedelta(hours=2)
    cached_fields: dict[AgentId, dict[str, FieldValue]] = {
        agent.id: {"repo_path": RepoPathField(path="org/repo", created=cached_created)},
    }
    fields, _errors = ds.compute(agents=(agent,), cached_fields=cached_fields, mngr_ctx=ctx)
    pr = fields[agent.id][FIELD_PR]
    ci = fields[agent.id][FIELD_CI]
    assert pr.created == cached_created
    assert ci.created == cached_created


def test_compute_uses_now_when_labels_carry_remote() -> None:
    """Labels are world data so when they carry a remote we use them and stamp
    `created=now`, even if a (potentially stale) cached repo_path is present.
    """
    ds = GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))
    response = _make_board_response(nodes=[_make_pr_node(head_branch="branch-1", repo="org/repo")])
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    stale_cached = datetime(2028, 1, 1, 0, 0, 18, tzinfo=timezone.utc) - timedelta(hours=2)
    cached_fields: dict[AgentId, dict[str, FieldValue]] = {
        agent.id: {"repo_path": RepoPathField(path="org/repo", created=stale_cached)},
    }
    fields, _errors = ds.compute(agents=(agent,), cached_fields=cached_fields, mngr_ctx=ctx)
    pr = fields[agent.id][FIELD_PR]
    delta = datetime.now(timezone.utc) - pr.created
    assert delta.total_seconds() < 60


def test_compute_disabled_pr_and_ci() -> None:
    ds = GitHubDataSource(config=GitHubDataSourceConfig(pr=False, ci=False, conflicts=False, unresolved=False))
    response = _make_board_response(nodes=[_make_pr_node(head_branch="branch-1", repo="org/repo")])
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    fields, _errors = ds.compute(agents=(agent,), cached_fields={}, mngr_ctx=ctx)
    agent_fields = fields.get(agent.id, {})
    assert FIELD_PR not in agent_fields
    assert FIELD_CI not in agent_fields


def test_compute_one_graphql_call_per_refresh() -> None:
    """Across multiple agents on multiple repos, exactly one HTTP request is made."""
    ds = GitHubDataSource()
    response = _make_board_response(
        nodes=[
            _make_pr_node(head_branch="b1", repo="org/r1", number=1),
            _make_pr_node(head_branch="b2", repo="org/r2", number=2),
            _make_pr_node(head_branch="b3", repo="org/r1", number=3),
        ]
    )
    cg = _make_board_cg(response)
    ctx = make_mngr_ctx_with_cg(cg)
    agents = (
        make_agent_details(name="a1", initial_branch="b1", labels={"remote": "git@github.com:org/r1.git"}),
        make_agent_details(name="a2", initial_branch="b2", labels={"remote": "git@github.com:org/r2.git"}),
        make_agent_details(name="a3", initial_branch="b3", labels={"remote": "git@github.com:org/r1.git"}),
    )
    fields, _errors = ds.compute(agents=agents, cached_fields={}, mngr_ctx=ctx)
    assert {a.id for a in agents} <= set(fields.keys())
    # One single HTTP request covers all three agents across two repos.
    assert cg.run_process_in_background.call_count == 1


def test_compute_query_contains_all_repo_branch_pairs() -> None:
    """The single GraphQL query should mention every (repo, branch) pair the
    agents need -- so downstream there is enough information to answer all of
    them in one round trip.
    """
    ds = GitHubDataSource()
    cg = _make_board_cg(_make_board_response(nodes=[]))
    ctx = make_mngr_ctx_with_cg(cg)
    agents = (
        make_agent_details(name="a1", initial_branch="b1", labels={"remote": "git@github.com:org/r1.git"}),
        make_agent_details(name="a2", initial_branch="b2", labels={"remote": "git@github.com:org/r2.git"}),
    )
    ds.compute(agents=agents, cached_fields={}, mngr_ctx=ctx)
    sent_cmd = cg.run_process_in_background.call_args[0][0]
    # cmd is ["gh", "api", "graphql", "-f", "query=..."]
    assert sent_cmd[:3] == ["gh", "api", "graphql"]
    query_arg = next(a for a in sent_cmd if a.startswith("query="))
    assert "repo:org/r1" in query_arg
    assert "repo:org/r2" in query_arg
    assert "head:b1" in query_arg
    assert "head:b2" in query_arg


def test_pr_info_construct() -> None:
    info = PrInfo(
        repo="org/repo",
        number=1,
        title="t",
        state=PrState.OPEN,
        url="https://example.com/pr/1",
        head_branch="b",
        is_draft=False,
        check_status=CiStatus.SUCCESS,
        has_conflicts=False,
        has_unresolved=False,
    )
    assert info.number == 1
    assert info.state == PrState.OPEN


def test_pr_field_display_links_each_pr_number_separately() -> None:
    """Every PR number is its own run with its own url, so the renderer can make each
    one individually clickable, and the joined text stays the cell's visible width.
    """
    field = make_pr_field(
        number=2392,
        state=PrState.MERGED,
        additional_prs=(make_additional_pr(2482),),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cell = field.display()
    assert cell.text == "#2392, #2482"
    assert [(run.text, run.url) for run in cell.runs] == [
        ("#2392", "https://github.com/org/repo/pull/2392"),
        (", ", None),
        ("#2482", "https://github.com/org/repo/pull/2482"),
    ]


@pytest.mark.parametrize(
    ("state", "is_draft", "expected_key"),
    (
        pytest.param(PrState.OPEN, False, PrColorKey.OPEN, id="open"),
        pytest.param(PrState.OPEN, True, PrColorKey.DRAFT, id="open-draft"),
        pytest.param(PrState.MERGED, False, PrColorKey.MERGED, id="merged"),
        pytest.param(PrState.MERGED, True, PrColorKey.MERGED, id="merged-draft"),
        pytest.param(PrState.CLOSED, False, PrColorKey.CLOSED, id="closed"),
        pytest.param(PrState.CLOSED, True, PrColorKey.CLOSED, id="closed-draft"),
    ),
)
def test_a_pr_is_colored_by_its_state_and_an_open_draft_by_draft(
    state: PrState, is_draft: bool, expected_key: PrColorKey
) -> None:
    assert pr_color_key(state, is_draft) == expected_key


def test_pr_field_display_in_colors_draws_every_pr_in_its_own_states_color_the_leading_one_included() -> None:
    field = make_pr_field(
        number=100,
        additional_prs=(
            make_additional_pr(101, PrState.OPEN),
            make_additional_pr(102, PrState.OPEN, is_draft=True),
            make_additional_pr(103, PrState.MERGED),
            make_additional_pr(104, PrState.CLOSED),
            make_additional_pr(105, PrState.CLOSED, is_draft=True),
        ),
        created=_ADDITIONAL_PRS_CREATED,
    )

    cell = field.display_in_colors(make_pr_colors(pr_colors=EXAMPLE_PR_COLORS))

    assert cell.text == "#100, #101, #102, #103, #104, #105"
    assert cell.color == "h71"
    assert [(run.text, run.color) for run in cell.runs] == [
        ("#100", "h71"),
        (", ", None),
        ("#101", "h71"),
        (", ", None),
        ("#102", None),
        (", ", None),
        ("#103", "light magenta"),
        (", ", None),
        ("#104", "dark red"),
        (", ", None),
        ("#105", "dark red"),
    ]


@pytest.mark.parametrize(
    ("state", "is_draft", "default_color", "example_color"),
    (
        pytest.param(PrState.OPEN, False, "h71", "h71", id="open"),
        pytest.param(PrState.OPEN, True, None, None, id="draft"),
        pytest.param(PrState.MERGED, False, "h135", "light magenta", id="merged"),
        pytest.param(PrState.CLOSED, False, "h167", "dark red", id="closed"),
    ),
)
def test_a_lone_pr_is_one_link_drawn_in_its_states_color(
    state: PrState, is_draft: bool, default_color: str | None, example_color: str | None
) -> None:
    field = make_pr_field(number=7, state=state, is_draft=is_draft, created=_ADDITIONAL_PRS_CREATED)
    url = "https://github.com/org/repo/pull/7"

    assert field.display_in_colors(make_pr_colors()) == CellDisplay(text="#7", url=url, color=default_color)
    assert field.display_in_colors(make_pr_colors(pr_colors=EXAMPLE_PR_COLORS)) == CellDisplay(
        text="#7", url=url, color=example_color
    )


def test_pr_field_display_draws_every_pr_in_the_default_text_color() -> None:
    field = make_pr_field(
        number=100,
        state=PrState.MERGED,
        additional_prs=(make_additional_pr(101, PrState.CLOSED), make_additional_pr(102, PrState.OPEN)),
        created=_ADDITIONAL_PRS_CREATED,
    )

    cell = field.display()

    assert cell.color is None
    assert [run.color for run in cell.runs] == [None, None, None, None, None]


def test_create_pr_url_field_display_in_colors_leaves_the_create_link_uncolored_and_colors_the_prs_after_it() -> None:
    field = CreatePrUrlField(
        url="https://github.com/org/repo/compare/mngr/fresh?expand=1",
        additional_prs=(make_additional_pr(110, PrState.MERGED),),
        created=_ADDITIONAL_PRS_CREATED,
    )

    cell = field.display_in_colors(make_pr_colors(pr_colors=EXAMPLE_PR_COLORS))

    assert cell.color is None
    assert [(run.text, run.color) for run in cell.runs] == [("+PR", None), (", ", None), ("#110", "light magenta")]


def test_pr_field_display_without_additional_prs_is_a_plain_single_link_cell() -> None:
    """A board without the option on must render precisely the cell it always has:
    one url on the cell itself and no runs for the renderer to lay out.
    """
    cell = make_pr_field(number=7, created=_ADDITIONAL_PRS_CREATED).display()
    assert cell.text == "#7"
    assert cell.url == "https://github.com/org/repo/pull/7"
    assert cell.runs == ()


def test_create_pr_url_field_display_lists_additional_prs_after_the_create_link() -> None:
    """The recorded branch having nothing to open yet does not hide the PRs the same
    worktree has on its other branches.
    """
    field = CreatePrUrlField(
        url="https://github.com/org/repo/compare/mngr/fresh?expand=1",
        additional_prs=(make_additional_pr(110),),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cell = field.display()
    assert cell.text == "+PR, #110"
    assert [(run.text, run.url) for run in cell.runs] == [
        ("+PR", "https://github.com/org/repo/compare/mngr/fresh?expand=1"),
        (", ", None),
        ("#110", "https://github.com/org/repo/pull/110"),
    ]


def test_pr_field_display_names_a_nested_repo_once_ahead_of_its_prs() -> None:
    """The PRs in a repository nested in the agent's work dir follow the agent's own
    under that repository's name, each number keeping its own link and state color.
    """
    field = make_pr_field(
        number=2392,
        additional_prs=(
            make_additional_pr(2482),
            make_additional_pr(1264, PrState.MERGED, nested_repo=_NESTED_REPO),
            make_additional_pr(1270, nested_repo=_NESTED_REPO),
        ),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cell = field.display_in_colors(make_pr_colors())
    assert cell.text == "#2392, #2482 · default-workspace-template #1264, #1270"
    assert [(run.text, run.url, run.color) for run in cell.runs] == [
        ("#2392", "https://github.com/org/repo/pull/2392", "h71"),
        (", ", None, None),
        ("#2482", "https://github.com/org/repo/pull/2482", "h71"),
        (" · default-workspace-template ", None, None),
        ("#1264", "https://github.com/imbue-ai/default-workspace-template/pull/1264", "h135"),
        (", ", None, None),
        ("#1270", "https://github.com/imbue-ai/default-workspace-template/pull/1270", "h71"),
    ]


def test_pr_field_display_groups_the_prs_of_each_nested_repo_under_its_own_name() -> None:
    """Two nested repositories are each named once, in the order their first PR is
    listed, however their PRs are interleaved.
    """
    field = make_pr_field(
        number=2392,
        additional_prs=(
            make_additional_pr(1264, nested_repo=_NESTED_REPO),
            make_additional_pr(77, nested_repo="imbue-ai/forever-claude-template"),
            make_additional_pr(1270, nested_repo=_NESTED_REPO),
            make_additional_pr(2482),
        ),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cell = field.display()
    assert cell.text == "#2392, #2482 · default-workspace-template #1264, #1270 · forever-claude-template #77"
    assert [(run.text, run.url) for run in cell.runs if run.url is not None] == [
        ("#2392", "https://github.com/org/repo/pull/2392"),
        ("#2482", "https://github.com/org/repo/pull/2482"),
        ("#1264", "https://github.com/imbue-ai/default-workspace-template/pull/1264"),
        ("#1270", "https://github.com/imbue-ai/default-workspace-template/pull/1270"),
        ("#77", "https://github.com/imbue-ai/forever-claude-template/pull/77"),
    ]


def test_create_pr_url_field_display_keeps_the_create_link_ahead_of_a_nested_repo_pr() -> None:
    field = CreatePrUrlField(
        url="https://github.com/org/repo/compare/mngr/fresh?expand=1",
        additional_prs=(
            make_additional_pr(970, nested_repo=_NESTED_REPO),
            make_additional_pr(989, nested_repo=_NESTED_REPO),
        ),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cell = field.display()
    assert cell.text == "+PR · default-workspace-template #970, #989"
    assert [(run.text, run.url) for run in cell.runs] == [
        ("+PR", "https://github.com/org/repo/compare/mngr/fresh?expand=1"),
        (" · default-workspace-template ", None),
        ("#970", "https://github.com/imbue-ai/default-workspace-template/pull/970"),
        (", ", None),
        ("#989", "https://github.com/imbue-ai/default-workspace-template/pull/989"),
    ]


def test_pr_fetch_failed_field_display_keeps_its_marker_and_color() -> None:
    field = PrFetchFailedField(repo="org/repo", created=_ADDITIONAL_PRS_CREATED)
    cell = field.display_in_colors(make_pr_colors(pr_colors=EXAMPLE_PR_COLORS))
    assert cell.text == "?"
    assert cell.color == "light red"
    assert cell.runs == ()


def test_github_data_source_pr_column_is_the_prs_column() -> None:
    """One column, always. It holds however many PRs the agent's worktree branches have,
    which is usually one.
    """
    ds = GitHubDataSource()
    assert ds.columns[FIELD_PR] == "PRS"
    assert FIELD_PR in ds.field_types


def test_github_data_source_has_no_pr_column_when_the_pr_field_is_off() -> None:
    ds = GitHubDataSource(config=GitHubDataSourceConfig(pr=False))
    assert FIELD_PR not in ds.columns


def _additional_prs_data_source() -> GitHubDataSource:
    """A data source with the per-PR extra columns off, so tests read the PR slot alone."""
    return GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))


def _make_agent_worktree(main_repo: Path, work_dir: Path, branch: str) -> None:
    """Add a linked worktree on its own new branch, the way mngr checks out an agent."""
    run_git_command(main_repo, "worktree", "add", "-b", branch, str(work_dir))


def _log_gh_invocations(tmp_path: Path, gh_response_path: Path, fake_gh_script: Path) -> Path:
    """Extend the stand-in `gh` to record one line per invocation, and return that log.

    The GraphQL document spans many lines, so each invocation's arguments are
    flattened onto one line and the log's line count is the invocation count.
    """
    gh_argv_log = tmp_path / "gh_argv.log"
    fake_gh_script.write_text(
        "#!/bin/sh\n"
        f'printf "%s " "$@" | tr -d "\\n" >> "{gh_argv_log}"\n'
        f'printf "\\n" >> "{gh_argv_log}"\n'
        f'exec cat "{gh_response_path}"\n'
    )
    return gh_argv_log


def test_compute_lists_a_follow_up_branch_pr_the_recorded_branch_misses(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """An agent whose worktree moved on to a second branch has two PRs, but mngr
    recorded only the first. The PR cell leads with the recorded branch -- the PR the
    board sections the row by -- and then lists the one the board used to miss.
    """
    work_dir = tmp_path / "agent_worktree"
    _make_agent_worktree(temp_git_repo, work_dir, "mngr/first-change")
    run_git_command(work_dir, "checkout", "-b", "mngr/follow-up")
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/first-change", number=2392),
                _make_pr_node(head_branch="mngr/follow-up", number=2482, is_draft=True),
            ]
        )
    )
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/first-change",
        work_dir=work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )

    fields, errors = _additional_prs_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    assert errors == []
    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 2392
    assert [(additional.number, additional.is_draft) for additional in pr_field.additional_prs] == [(2482, True)]
    assert pr_field.display().text == "#2392, #2482"


def test_compute_lists_a_merged_pr_and_omits_a_branch_that_never_became_one(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """PRs are listed whatever their state -- what a worktree shipped is exactly what
    the column is for -- while a branch checked out in passing that never became a PR
    contributes nothing, which is what keeps the reflog's branch list from turning
    into noise.
    """
    work_dir = tmp_path / "agent_worktree"
    _make_agent_worktree(temp_git_repo, work_dir, "mngr/recorded-work")
    run_git_command(work_dir, "checkout", "-b", "mngr/shipped")
    run_git_command(work_dir, "checkout", "-b", "mngr/abandoned")
    run_git_command(work_dir, "checkout", "mngr/recorded-work")
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/recorded-work", number=2482),
                _make_pr_node(head_branch="mngr/shipped", number=2392, state="MERGED"),
            ]
        )
    )
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/recorded-work",
        work_dir=work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )

    fields, _errors = _additional_prs_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 2482
    # `mngr/abandoned` has no PR, so it contributes nothing at all.
    assert [(additional.number, additional.state) for additional in pr_field.additional_prs] == [
        (2392, PrState.MERGED)
    ]
    assert pr_field.display().text == "#2482, #2392"


def test_compute_queries_every_worktree_branch_in_the_one_request(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path, fake_gh_script: Path
) -> None:
    """The extra branches ride along in the board's single GraphQL request rather
    than costing one `gh` invocation each.
    """
    work_dir = tmp_path / "agent_worktree"
    _make_agent_worktree(temp_git_repo, work_dir, "mngr/first-change")
    run_git_command(work_dir, "checkout", "-b", "mngr/follow-up")
    gh_response_path.write_text(_make_board_response(nodes=[]))
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/first-change",
        work_dir=work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )
    gh_argv_log = _log_gh_invocations(tmp_path, gh_response_path, fake_gh_script)

    _additional_prs_data_source().compute(agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg))

    invocations = gh_argv_log.read_text().splitlines()
    assert len(invocations) == 1
    assert "head:mngr/first-change" in invocations[0]
    assert "head:mngr/follow-up" in invocations[0]


def test_compute_queries_no_branches_for_an_agent_with_none_recorded(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path, fake_gh_script: Path
) -> None:
    """mngr records no branch for an agent created on a pre-existing one, and the PR
    cell is built around the recorded branch, so such an agent has no cell to fill.
    Reading its worktree and widening the shared query for it would spend a budget
    other agents need on a result nothing renders.
    """
    branchless_work_dir = tmp_path / "branchless_worktree"
    _make_agent_worktree(temp_git_repo, branchless_work_dir, "mngr/unrecorded-work")
    recorded_work_dir = tmp_path / "recorded_worktree"
    _make_agent_worktree(temp_git_repo, recorded_work_dir, "mngr/recorded-work")
    gh_response_path.write_text(_make_board_response(nodes=[]))
    branchless_agent = make_agent_details(
        name="a1",
        initial_branch=None,
        work_dir=branchless_work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )
    recorded_agent = make_agent_details(
        name="a2",
        initial_branch="mngr/recorded-work",
        work_dir=recorded_work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )
    gh_argv_log = _log_gh_invocations(tmp_path, gh_response_path, fake_gh_script)

    fields, _errors = _additional_prs_data_source().compute(
        agents=(branchless_agent, recorded_agent), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    assert branchless_agent.id not in fields
    invocations = gh_argv_log.read_text().splitlines()
    assert len(invocations) == 1
    assert "head:mngr/recorded-work" in invocations[0]
    assert "mngr/unrecorded-work" not in invocations[0]


def test_compute_falls_back_to_the_recorded_branch_without_a_local_worktree(
    test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """A remote agent exposes no worktree to read branches from, so its cell is just
    the PR on the branch mngr recorded -- exactly what it was before this option.
    """
    gh_response_path.write_text(_make_board_response(nodes=[_make_pr_node(head_branch="mngr/remote-work", number=17)]))
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/remote-work",
        provider_name="some-remote-provider",
        labels={"remote": "git@github.com:org/repo.git"},
    )

    fields, _errors = _additional_prs_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 17
    assert pr_field.additional_prs == ()


def test_compute_carries_the_cached_pr_cell_whole_through_a_failed_fetch() -> None:
    """The additional PRs live in the same field as the recorded branch's PR, so the
    existing cached-PR fallback carries the whole cell as one consistent snapshot --
    there is no second value that could survive while its neighbour did not.
    """
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    cached_pr = make_pr_field(
        number=7,
        head_branch="branch-1",
        additional_prs=(make_additional_pr(42),),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"), returncode=1, stdout="", stderr="boom"
    )

    fields, errors = _additional_prs_data_source().compute(
        agents=(agent,),
        cached_fields={agent.id: {FIELD_PR: cached_pr}},
        mngr_ctx=make_mngr_ctx_with_cg(cg),
    )

    assert len(errors) > 0
    assert fields[agent.id][FIELD_PR] == cached_pr


def test_compute_drops_a_cached_pr_cell_recorded_against_another_branch() -> None:
    """A cached cell built while the agent was on a different recorded branch describes
    work it has moved off, so it is dropped rather than misattributed -- additional PRs
    and all.
    """
    agent = make_agent_details(name="a1", initial_branch="branch-1", labels={"remote": "git@github.com:org/repo.git"})
    cached_pr = make_pr_field(
        number=7,
        head_branch="some-other-branch",
        additional_prs=(make_additional_pr(42),),
        created=_ADDITIONAL_PRS_CREATED,
    )
    cg = MagicMock()
    cg.run_process_in_background.side_effect = ProcessError(
        command=("gh", "api", "graphql"), returncode=1, stdout="", stderr="boom"
    )

    fields, _errors = _additional_prs_data_source().compute(
        agents=(agent,),
        cached_fields={agent.id: {FIELD_PR: cached_pr}},
        mngr_ctx=make_mngr_ctx_with_cg(cg),
    )

    assert isinstance(fields[agent.id][FIELD_PR], PrFetchFailedField)


def test_compute_degrades_to_the_recorded_branch_when_the_work_dir_is_not_a_repo(
    tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path, fake_gh_script: Path
) -> None:
    """A work dir git cannot read yields no branch history, and the cell falls back to
    exactly the single-PR cell the column has always shown -- no error, no empty cell.
    """
    work_dir = tmp_path / "not_a_repo"
    work_dir.mkdir()
    gh_response_path.write_text(_make_board_response(nodes=[_make_pr_node(head_branch="mngr/only", number=5)]))
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/only",
        work_dir=work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )
    gh_argv_log = _log_gh_invocations(tmp_path, gh_response_path, fake_gh_script)

    fields, errors = _additional_prs_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    assert errors == []
    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 5
    assert pr_field.additional_prs == ()
    cell = pr_field.display()
    assert cell.text == "#5"
    assert cell.url == "https://github.com/org/repo/pull/5"
    assert cell.runs == ()
    assert len(gh_argv_log.read_text().splitlines()) == 1


def _nested_repos_data_source() -> GitHubDataSource:
    """A data source that reads the repositories under `.external_worktrees/`, with the per-PR extra columns off."""
    return GitHubDataSource(
        config=GitHubDataSourceConfig(conflicts=False, unresolved=False), nested_repo_globs=_NESTED_REPO_GLOBS
    )


def _default_section_of(fields: dict[str, FieldValue]) -> SectionId:
    """The section the default rules put an agent with these fields into."""
    snapshot = make_board_snapshot(entries=(make_board_entry(fields=fields),))
    return arrange_board_entries(snapshot, default_board_sections()).entries[0].section


def _make_nested_clone(nested_dir: Path, origin_url: str | None, *branches: str) -> None:
    """Create a repository of its own at a nested dir and check out each new branch in turn."""
    init_git_repo(nested_dir)
    if origin_url is not None:
        run_git_command(nested_dir, "remote", "add", "origin", origin_url)
    for branch in branches:
        run_git_command(nested_dir, "checkout", "-b", branch)


def _make_local_agent(main_repo: Path, work_dir: Path, branch: str, name: str = "a1") -> AgentDetails:
    """A local agent on its own linked worktree of the checkout of `org/repo`."""
    _make_agent_worktree(main_repo, work_dir, branch)
    return make_agent_details(
        name=name, initial_branch=branch, work_dir=work_dir, labels={"remote": "git@github.com:org/repo.git"}
    )


def test_resolve_worktree_branches_reads_a_nested_clone_and_a_nested_linked_worktree_under_their_own_origins(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup
) -> None:
    """Both shapes of nested repository contribute the branch they have checked out and
    their checkout history, each under the GitHub repository its own `origin` names.
    """
    work_dir = tmp_path / "agent_worktree"
    agent = _make_local_agent(temp_git_repo, work_dir, "mngr/agent-work")
    _make_nested_clone(
        work_dir / ".external_worktrees" / "default-workspace-template",
        _NESTED_REPO_ORIGIN,
        "mngr/dwt-first",
        "mngr/dwt-second",
    )
    herdr_clone = tmp_path / "herdr_clone"
    _make_nested_clone(herdr_clone, "https://github.com/herdrdev/herdr.git")
    herdr_worktree = work_dir / ".external_worktrees" / "herdr"
    run_git_command(herdr_clone, "worktree", "add", "-b", "mngr/herdr-first", str(herdr_worktree))
    run_git_command(herdr_worktree, "checkout", "-b", "mngr/herdr-second")
    run_git_command(herdr_worktree, "checkout", "mngr/herdr-first")

    pairs_by_agent = _resolve_worktree_branches([agent], {agent.id: "org/repo"}, _NESTED_REPO_GLOBS, test_cg)

    assert pairs_by_agent == {
        agent.id: (
            ("org/repo", "mngr/agent-work"),
            (_NESTED_REPO, "mngr/dwt-second"),
            (_NESTED_REPO, "mngr/dwt-first"),
            ("herdrdev/herdr", "mngr/herdr-first"),
            ("herdrdev/herdr", "mngr/herdr-second"),
        )
    }


def test_resolve_worktree_branches_skips_a_nested_dir_that_names_no_github_repo(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup
) -> None:
    """A glob match that is not a repository, is a linked worktree whose clone is gone,
    has no `origin`, or has one that is not on GitHub has no pull request to look up.
    The plain directory sits inside a repository that does have a GitHub `origin`,
    which git would answer for it.
    """
    run_git_command(temp_git_repo, "remote", "add", "origin", "git@github.com:org/enclosing.git")
    work_dir = tmp_path / "agent_worktree"
    agent = _make_local_agent(temp_git_repo, work_dir, "mngr/agent-work")
    nested_root = work_dir / ".external_worktrees"
    (nested_root / "not-a-repo").mkdir(parents=True)
    (nested_root / "clone-gone").mkdir()
    (nested_root / "clone-gone" / ".git").write_text(f"gitdir: {tmp_path}/gone/.git/worktrees/clone-gone\n")
    _make_nested_clone(nested_root / "no-origin", None, "mngr/local-only")
    _make_nested_clone(nested_root / "elsewhere", "git@gitlab.com:org/elsewhere.git", "mngr/on-gitlab")

    pairs_by_agent = _resolve_worktree_branches([agent], {agent.id: "org/repo"}, _NESTED_REPO_GLOBS, test_cg)

    assert pairs_by_agent == {agent.id: (("org/repo", "mngr/agent-work"),)}


@pytest.mark.parametrize(
    ("nested_repo_globs", "expected_nested_branches"),
    (
        pytest.param((), (), id="no-globs"),
        pytest.param((".external_worktrees/*",), ("mngr/in-shipped-place",), id="shipped-glob"),
        pytest.param(("checkouts/*/repo",), ("mngr/in-custom-place",), id="custom-glob"),
        pytest.param(
            (".external_worktrees/*", "checkouts/*/repo"),
            ("mngr/in-shipped-place", "mngr/in-custom-place"),
            id="both-globs",
        ),
    ),
)
def test_resolve_worktree_branches_reads_nested_repos_only_where_the_globs_point(
    nested_repo_globs: tuple[str, ...],
    expected_nested_branches: tuple[str, ...],
    temp_git_repo: Path,
    tmp_path: Path,
    test_cg: ConcurrencyGroup,
) -> None:
    work_dir = tmp_path / "agent_worktree"
    agent = _make_local_agent(temp_git_repo, work_dir, "mngr/agent-work")
    _make_nested_clone(work_dir / ".external_worktrees" / "dwt", _NESTED_REPO_ORIGIN, "mngr/in-shipped-place")
    _make_nested_clone(work_dir / "checkouts" / "team" / "repo", _NESTED_REPO_ORIGIN, "mngr/in-custom-place")

    pairs_by_agent = _resolve_worktree_branches([agent], {agent.id: "org/repo"}, nested_repo_globs, test_cg)

    assert pairs_by_agent == {
        agent.id: (
            ("org/repo", "mngr/agent-work"),
            *((_NESTED_REPO, branch) for branch in expected_nested_branches),
        )
    }


def test_compute_lists_a_nested_repo_pr_on_the_agent_that_holds_the_repo_and_no_other(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path, fake_gh_script: Path
) -> None:
    """A PR opened from a repository nested in one agent's work dir is found by the board's
    one search and joins that agent's cell after its own PR. The row's other columns
    still describe the agent's own PR.
    """
    holder_work_dir = tmp_path / "holder_worktree"
    holder = _make_local_agent(temp_git_repo, holder_work_dir, "mngr/holder-work", name="holder")
    other = _make_local_agent(temp_git_repo, tmp_path / "other_worktree", "mngr/other-work", name="other")
    _make_nested_clone(
        holder_work_dir / ".external_worktrees" / "default-workspace-template", _NESTED_REPO_ORIGIN, "mngr/dwt-change"
    )
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/holder-work", number=2392),
                _make_pr_node(head_branch="mngr/other-work", number=2400),
                _make_pr_node(
                    head_branch="mngr/dwt-change",
                    number=1264,
                    repo=_NESTED_REPO,
                    state="MERGED",
                    rollup_state="FAILURE",
                ),
            ]
        )
    )
    gh_argv_log = _log_gh_invocations(tmp_path, gh_response_path, fake_gh_script)

    fields, errors = _nested_repos_data_source().compute(
        agents=(holder, other), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    assert errors == []
    invocations = gh_argv_log.read_text().splitlines()
    assert len(invocations) == 1
    assert "repo:org/repo" in invocations[0]
    assert f"repo:{_NESTED_REPO}" in invocations[0]
    assert "head:mngr/dwt-change" in invocations[0]
    holder_pr = fields[holder.id][FIELD_PR]
    assert isinstance(holder_pr, PrField)
    assert holder_pr.number == 2392
    assert holder_pr.additional_prs == (
        AdditionalPrReference(
            number=1264,
            url=f"https://github.com/{_NESTED_REPO}/pull/1264",
            state=PrState.MERGED,
            is_draft=False,
            repo=_NESTED_REPO,
        ),
    )
    assert [(run.text, run.url, run.color) for run in holder_pr.display_in_colors(make_pr_colors()).runs] == [
        ("#2392", "https://github.com/org/repo/pull/2392", "h71"),
        (" · default-workspace-template ", None, None),
        ("#1264", f"https://github.com/{_NESTED_REPO}/pull/1264", "h135"),
    ]
    assert fields[holder.id][FIELD_CI] == CiField(status=CiStatus.SUCCESS, created=holder_pr.created)
    assert _default_section_of(fields[holder.id]) == SectionId("PR_BEING_REVIEWED")
    other_pr = fields[other.id][FIELD_PR]
    assert isinstance(other_pr, PrField)
    assert other_pr.number == 2400
    assert other_pr.additional_prs == ()


def test_compute_keeps_the_create_link_of_an_agent_whose_only_pr_is_in_a_nested_repo(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """The recorded branch still leads the cell and sections the row, so an agent with
    no PR of its own stays under "no PR yet" with its create link, followed by the PR
    it opened from the nested repository.
    """
    work_dir = tmp_path / "agent_worktree"
    agent = _make_local_agent(temp_git_repo, work_dir, "mngr/no-pr-yet")
    _make_nested_clone(
        work_dir / ".external_worktrees" / "default-workspace-template", _NESTED_REPO_ORIGIN, "mngr/dwt-change"
    )
    gh_response_path.write_text(
        _make_board_response(nodes=[_make_pr_node(head_branch="mngr/dwt-change", number=1264, repo=_NESTED_REPO)])
    )

    fields, errors = _nested_repos_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    assert errors == []
    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, CreatePrUrlField)
    assert [(run.text, run.url) for run in pr_field.display().runs] == [
        ("+PR", "https://github.com/org/repo/compare/mngr/no-pr-yet?expand=1"),
        (" · default-workspace-template ", None),
        ("#1264", f"https://github.com/{_NESTED_REPO}/pull/1264"),
    ]
    assert FIELD_CI not in fields[agent.id]
    assert _default_section_of(fields[agent.id]) == SectionId("STILL_COOKING")


def test_compute_lists_a_pr_reached_by_two_paths_once(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """A second clone of the agent's own repository on branches its worktree also hosted,
    and two clones of one nested repository on the same branch, each reach a PR twice.
    """
    work_dir = tmp_path / "agent_worktree"
    agent = _make_local_agent(temp_git_repo, work_dir, "mngr/first-change")
    run_git_command(work_dir, "checkout", "-b", "mngr/follow-up")
    nested_root = work_dir / ".external_worktrees"
    _make_nested_clone(nested_root / "repo", "https://github.com/org/repo.git", "mngr/first-change", "mngr/follow-up")
    _make_nested_clone(nested_root / "dwt", _NESTED_REPO_ORIGIN, "mngr/dwt-change")
    _make_nested_clone(nested_root / "dwt-second-clone", _NESTED_REPO_ORIGIN, "mngr/dwt-change")
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/first-change", number=2392),
                _make_pr_node(head_branch="mngr/follow-up", number=2482),
                _make_pr_node(head_branch="mngr/dwt-change", number=1264, repo=_NESTED_REPO),
            ]
        )
    )

    fields, _errors = _nested_repos_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 2392
    assert [(additional.number, additional.repo) for additional in pr_field.additional_prs] == [
        (2482, None),
        (1264, _NESTED_REPO),
    ]
    assert pr_field.display().text == "#2392, #2482 · default-workspace-template #1264"


def test_compute_matches_a_repo_whose_remote_spells_it_in_another_case(
    temp_git_repo: Path, tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path
) -> None:
    """GitHub repository names are case-insensitive and a clone URL is typed by hand, so a
    remote need not spell a repository the way GitHub answers with it.
    """
    work_dir = tmp_path / "agent_worktree"
    _make_agent_worktree(temp_git_repo, work_dir, "mngr/agent-work")
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/agent-work",
        work_dir=work_dir,
        labels={"remote": "git@github.com:Org/Repo.git"},
    )
    _make_nested_clone(
        work_dir / ".external_worktrees" / "dwt",
        "https://github.com/Imbue-AI/Default-Workspace-Template.git",
        "mngr/dwt-change",
    )
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/agent-work", number=7),
                _make_pr_node(head_branch="mngr/dwt-change", number=1264, repo=_NESTED_REPO),
            ]
        )
    )

    fields, _errors = _nested_repos_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 7
    assert pr_field.additional_prs == (
        AdditionalPrReference(
            number=1264,
            url=f"https://github.com/{_NESTED_REPO}/pull/1264",
            state=PrState.OPEN,
            is_draft=False,
            repo=_NESTED_REPO,
        ),
    )


def test_compute_reads_no_nested_repo_for_an_agent_on_another_host(
    tmp_path: Path, test_cg: ConcurrencyGroup, gh_response_path: Path, fake_gh_script: Path
) -> None:
    """A remote agent's work dir is a path on its own host, so a directory at that path
    on this machine is not that agent's to read.
    """
    work_dir = tmp_path / "same_path_on_this_machine"
    _make_nested_clone(work_dir / ".external_worktrees" / "dwt", _NESTED_REPO_ORIGIN, "mngr/dwt-change")
    gh_response_path.write_text(
        _make_board_response(
            nodes=[
                _make_pr_node(head_branch="mngr/remote-work", number=17),
                _make_pr_node(head_branch="mngr/dwt-change", number=1264, repo=_NESTED_REPO),
            ]
        )
    )
    agent = make_agent_details(
        name="a1",
        initial_branch="mngr/remote-work",
        provider_name="some-remote-provider",
        work_dir=work_dir,
        labels={"remote": "git@github.com:org/repo.git"},
    )
    gh_argv_log = _log_gh_invocations(tmp_path, gh_response_path, fake_gh_script)

    fields, _errors = _nested_repos_data_source().compute(
        agents=(agent,), cached_fields={}, mngr_ctx=make_mngr_ctx_with_cg(test_cg)
    )

    pr_field = fields[agent.id][FIELD_PR]
    assert isinstance(pr_field, PrField)
    assert pr_field.number == 17
    assert pr_field.additional_prs == ()
    assert pr_field.display().text == "#17"
    assert _NESTED_REPO not in gh_argv_log.read_text()


_BUDGET_REPO = "org/repo"


def _make_budget_inputs(
    agent_count: int, branches_per_agent: int
) -> tuple[list[str], dict[AgentId, tuple[tuple[str, str], ...]]]:
    """Build one board's worth of recorded branches and worktree (repo, branch) pairs.

    Each agent's pairs lead with its own recorded branch, the way
    `_resolve_worktree_branches` orders them.
    """
    required_branches: list[str] = []
    branches_by_agent: dict[AgentId, tuple[tuple[str, str], ...]] = {}
    for agent_index in range(agent_count):
        recorded = f"mngr/agent-{agent_index:04d}-recorded-work"
        required_branches.append(recorded)
        branches_by_agent[AgentId.generate()] = (
            (_BUDGET_REPO, recorded),
            *(
                (_BUDGET_REPO, f"mngr/agent-{agent_index:04d}-extra-{rank:02d}")
                for rank in range(branches_per_agent - 1)
            ),
        )
    return required_branches, branches_by_agent


def test_select_branches_within_query_budget_keeps_everything_when_it_fits() -> None:
    required_branches, branches_by_agent = _make_budget_inputs(agent_count=5, branches_per_agent=4)

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, branches_by_agent
    )

    assert selected == branches_by_agent
    assert dropped_branch_count == 0


def test_select_branches_within_query_budget_never_drops_a_recorded_branch() -> None:
    """The row's section and its CI column are keyed off the recorded branch, so
    widening the lookup for the additional PRs must never cost the board a branch it
    already looked up.
    """
    required_branches, branches_by_agent = _make_budget_inputs(agent_count=200, branches_per_agent=8)

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, branches_by_agent
    )

    assert dropped_branch_count > 0
    kept = {branch for branches in selected.values() for _repo, branch in branches}
    assert set(required_branches) <= kept


def test_select_branches_within_query_budget_spends_it_round_robin_across_agents() -> None:
    """An overrunning board loses breadth evenly: every agent gets its
    highest-priority worktree branch before any agent gets its second.
    """
    required_branches, branches_by_agent = _make_budget_inputs(agent_count=100, branches_per_agent=8)

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, branches_by_agent
    )

    assert dropped_branch_count > 0
    extras_kept_per_agent = [len(branches) - 1 for branches in selected.values()]
    assert min(extras_kept_per_agent) >= 1
    assert max(extras_kept_per_agent) - min(extras_kept_per_agent) <= 1


def test_select_branches_within_query_budget_keeps_the_query_short_enough_for_github() -> None:
    """GitHub answers an over-long search query with an empty body, which fails the
    whole board fetch -- PR and CI columns included, not just the multi-PR one.
    """
    required_branches, branches_by_agent = _make_budget_inputs(agent_count=100, branches_per_agent=8)

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, branches_by_agent
    )

    assert dropped_branch_count > 0
    queried_branches = [*required_branches, *(branch for branches in selected.values() for _repo, branch in branches)]
    assert len(_build_search_query([_BUDGET_REPO], queried_branches)) <= _MAX_SEARCH_QUERY_LENGTH


def test_select_branches_within_query_budget_admits_nothing_when_recorded_branches_fill_it() -> None:
    """A board whose recorded branches alone overrun the budget is already broken for
    reasons the multi-PR column did not cause; it must not make matters worse.
    """
    required_branches, branches_by_agent = _make_budget_inputs(agent_count=800, branches_per_agent=8)

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, branches_by_agent
    )

    assert dropped_branch_count > 0
    assert all(branches == (branches[0],) for branches in selected.values())


def test_select_branches_within_query_budget_on_no_worktree_branches() -> None:
    required_branches, _branches_by_agent = _make_budget_inputs(agent_count=3, branches_per_agent=1)

    assert _select_branches_within_query_budget([_BUDGET_REPO], required_branches, {}) == ({}, 0)


def test_select_branches_within_query_budget_counts_the_repo_clause_a_nested_repo_adds() -> None:
    """A nested repository lengthens the query by its own `repo:` clause as well as by its
    branches, and both count against the length GitHub accepts.
    """
    required_branches, own_pairs_by_agent = _make_budget_inputs(agent_count=100, branches_per_agent=3)
    pairs_by_agent = {
        agent_id: (*pairs, (f"some-org/nested-repository-{agent_index:04d}", f"mngr/nested-{agent_index:04d}"))
        for agent_index, (agent_id, pairs) in enumerate(own_pairs_by_agent.items())
    }

    selected, dropped_branch_count = _select_branches_within_query_budget(
        [_BUDGET_REPO], required_branches, pairs_by_agent
    )

    assert dropped_branch_count > 0
    queried_pairs = [pair for pairs in selected.values() for pair in pairs]
    assert any(repo != _BUDGET_REPO for repo, _branch in queried_pairs)
    queried_query = _build_search_query(
        [repo for repo, _branch in queried_pairs], [*required_branches, *(branch for _repo, branch in queried_pairs)]
    )
    assert len(queried_query) <= _MAX_SEARCH_QUERY_LENGTH
