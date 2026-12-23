# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Paginated label reads for pull-request selection."""

from __future__ import annotations

from typing import Any

import bot_github as github
from pull_checks import nodes_of, require_object

LABELS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequest(number: $number) {
      number
      labels(first: 50, after: $cursor) {
        nodes { name }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def labels_of(pull: dict[str, Any], repository: str, number: int) -> list[str]:
    """Read every label page, refusing malformed or non-advancing cursors."""
    owner, _, name = repository.partition("/")
    context = f"{repository}#{number}"
    labels = pull.get("labels")
    result: list[str] = []
    cursors: set[str] = set()
    while True:
        connection = require_object(labels, context)
        result.extend(
            github.require_str(node, "name", context)
            for node in nodes_of(connection, context)
        )
        page_info = require_object(connection.get("pageInfo"), context)
        has_next_page = page_info.get("hasNextPage")
        if not isinstance(has_next_page, bool):
            raise github.GitHubError(f"{context}: missing or invalid 'hasNextPage'")
        if not has_next_page:
            return result
        cursor = github.require_str(page_info, "endCursor", context)
        if not cursor or cursor in cursors:
            raise github.GitHubError(f"{context}: invalid label page cursor")
        cursors.add(cursor)
        repo_node = github.graphql(
            LABELS_QUERY,
            {
                "owner": owner,
                "name": name,
                "number": number,
                "cursor": cursor,
            },
            read=True,
        ).get("repository")
        if repo_node is None:
            raise github.GitHubError(f"{context}: repository missing from label page")
        repo_data = require_object(repo_node, context)
        full = github.require_str(repo_data, "nameWithOwner", context)
        if full.lower() != repository.lower():
            raise github.GitHubError(f"{context}: label page repository does not match")
        next_pull = repo_data.get("pullRequest")
        if next_pull is None:
            raise github.GitHubError(f"{context}: pull request missing from label page")
        next_data = require_object(next_pull, context)
        if github.require_int(next_data, "number", context) != number:
            raise github.GitHubError(
                f"{context}: label page pull request does not match"
            )
        labels = next_data.get("labels")
