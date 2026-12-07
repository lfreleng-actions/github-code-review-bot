# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Pairing rules that read a dependency manifest change as a bump.

A pin-only change to a manifest is trivial when the same dependencies
move to other versions in place and nothing else changes. Each manifest
format splits a changed line into an identifier and a spec whose
version fields are set aside; ``pin_bumps`` then pairs the removed
lines with the added ones within each block of changed lines.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable

# A pip pin, a hash continuation, a comment or a blank line.
REQUIREMENT_LINE_RE = re.compile(
    r"^[+-]\s*(?:#.*|--hash=\S+\s*\\?|[A-Za-z0-9_.\[\]-]+(?:\[[^\]]*\])?"
    r"\s*[=<>~!]=?[^\\#]*\\?\s*(?:#.*)?)?\s*$"
)
# A bare "=" is TOML assignment, not a version pin, so a changed
# "[tool]" setting never passes as a dependency bump.
PYPROJECT_LINE_RE = re.compile(
    r'^[+-]\s*"?[A-Za-z0-9_.\[\]-]+\s*(\[[^\]]*\])?\s*(?:[<>~!]=?|==)[^"]*"?,?\s*$'
)
PACKAGE_JSON_LINE_RE = re.compile(r'^[+-]\s*"[^"]+":\s*"[~^]?\d[^"]*",?\s*$')
GO_MOD_LINE_RE = re.compile(r"^[+-]\s+\S+\s+v\d\S*(\s*//.*)?$")
CARGO_LINE_RE = re.compile(
    r'^[+-]\s*[A-Za-z0-9_-]+\s*=\s*("[^"]*"|\{.*version\s*=.*\})\s*$'
)
# What a pin bump may change: each maximal version token, as in
# "1.0.2", "2.0.0rc1" or "0.3.8+build", reads as one placeholder.
VERSION_TOKEN_RE = re.compile(r"[0-9][0-9A-Za-z.+-]*")
PYTHON_PIN_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9_.-]+)\s*(?P<extras>\[[^\]]*\])?(?P<spec>.*)$"
)
PEP503_RUN_RE = re.compile(r"[-_.]+")
PACKAGE_JSON_PIN_RE = re.compile(r'^"(?P<key>[^"]+)":\s*"(?P<value>[^"]*)",?$')
PACKAGE_JSON_VERSION_RE = re.compile(r"[~^]?[0-9][0-9A-Za-z.+-]*")
GO_MOD_PIN_RE = re.compile(r"^(?P<module>\S+)\s+(?P<spec>.*)$")
CARGO_PIN_RE = re.compile(r"^(?P<crate>[A-Za-z0-9_-]+)\s*=\s*(?P<value>.*)$")
CARGO_VERSION_ONLY_RE = re.compile(r'^\{\s*version\s*=\s*(?P<version>"[^"]*")\s*\}$')
TOML_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')
# The text before a string that makes it the inline table's version.
CARGO_VERSION_KEY_RE = re.compile(r"(?:^|[{,])\s*version\s*=\s*$")
# A pip comment: a "#" at the start or after whitespace.
PIP_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")

# A changed line that pairs with nothing: a hash continuation, a
# comment or a blank line in a requirements file.
UNPAIRED = ("", "")
Pin = tuple[str, str]


def version_free(spec: str) -> str:
    """A version field with every version token replaced by one placeholder."""
    return VERSION_TOKEN_RE.sub("#", spec)


def change_blocks(patch: str) -> list[list[str]]:
    """The runs of changed lines of a REST patch, split at context lines.

    A hunk header or a context line ends a run; the "No newline" note
    does not, since it sits beside a line changed in place.
    """
    blocks: list[list[str]] = [[]]
    for line in patch.splitlines():
        if line[:1] in {"+", "-"}:
            blocks[-1].append(line)
        elif not line.startswith("\\") and blocks[-1]:
            blocks.append([])
    return [block for block in blocks if block]


def normalised_name(name: str) -> str:
    """A package or extra name after PEP 503 (and PEP 685) folding."""
    return PEP503_RUN_RE.sub("-", name.strip()).lower()


def python_pin(requirement: str) -> Pin | None:
    """A Python requirement as (normalised name with extras, spec)."""
    found = PYTHON_PIN_RE.match(requirement)
    if found is None:
        return None
    name = normalised_name(found["name"])
    inside = (found["extras"] or "[]")[1:-1]
    extras = sorted({normalised_name(extra) for extra in inside.split(",")} - {""})
    if extras:
        name += "[" + ",".join(extras) + "]"
    versions, _, marker = found["spec"].partition(";")
    spec = version_free(versions.strip())
    if marker:
        spec += "; " + " ".join(marker.split())
    return name, spec


def requirements_pin(added: bool, content: str) -> Pin | None:
    """A requirements line as a pin; a pip option line is never one."""
    if content.startswith("--hash=") or not content or content.startswith("#"):
        return UNPAIRED
    if content.startswith("-"):
        return None
    return python_pin(PIP_COMMENT_RE.sub("", content.rstrip("\\ \t")))


def pyproject_pin(added: bool, content: str) -> Pin | None:
    """A quoted dependency entry of a pyproject.toml array as a pin."""
    return python_pin(content.rstrip(",").strip().strip('"'))


def package_json_pin(added: bool, content: str) -> Pin | None:
    """A package.json dependency; an added value must be a bare version."""
    found = PACKAGE_JSON_PIN_RE.match(content)
    if found is None:
        return None
    if added and not PACKAGE_JSON_VERSION_RE.fullmatch(found["value"]):
        return None
    return found["key"], version_free(found["value"])


def go_mod_pin(added: bool, content: str) -> Pin | None:
    """A go.mod require line as (module path, spec)."""
    found = GO_MOD_PIN_RE.match(content)
    if found is None:
        return None
    version, _, rest = found["spec"].partition(" ")
    return found["module"], version_free(version) + " " + rest.strip()


def cargo_pin(added: bool, content: str) -> Pin | None:
    """A Cargo.toml dependency; ``{ version = "X" }`` reads as ``"X"``."""
    found = CARGO_PIN_RE.match(content)
    if found is None:
        return None
    value = found["value"]
    version_only = CARGO_VERSION_ONLY_RE.match(value)
    if version_only is not None:
        value = version_only["version"]
    if not value.startswith("{"):
        return found["crate"], version_free(value)
    return found["crate"], cargo_table_spec(value)


def cargo_table_spec(table: str) -> str:
    """An inline table with its ``version`` string alone version-free.

    Every other key and value stays verbatim, so a changed ``package``,
    ``git``, ``registry`` or feature name keeps the pins distinct.
    """
    parts: list[str] = []
    last = 0
    for found in TOML_STRING_RE.finditer(table):
        before = table[last : found.start()]
        literal = found[0]
        if CARGO_VERSION_KEY_RE.search(before):
            literal = version_free(literal)
        parts += [before, literal]
        last = found.end()
    return "".join([*parts, table[last:]])


def pin_bumps(
    pattern: re.Pattern[str], pin: Callable[[bool, str], Pin | None]
) -> Callable[[str], bool]:
    """A patch rule satisfied only by version bumps of the same dependencies.

    Every changed line must match the pin pattern, and in each block of
    changed lines between context lines the removed pins must pair with
    the added ones once version fields are set aside. Pairing per block
    keeps a dependency moved to another section from passing as a bump.
    """

    def block_bumps(lines: list[str]) -> bool:
        sides: dict[str, Counter[Pin]] = {"-": Counter(), "+": Counter()}
        for line in lines:
            if not pattern.match(line):
                return False
            parsed = pin(line[0] == "+", line[1:].strip())
            if parsed is None:
                return False
            if parsed != UNPAIRED:
                sides[line[0]][parsed] += 1
        return sides["-"] == sides["+"]

    return lambda patch: all(block_bumps(block) for block in change_blocks(patch))


# Manifests whose only trivial change is a version pin, by basename.
PIN_RULES: dict[str, Callable[[str], bool]] = {
    "pyproject.toml": pin_bumps(PYPROJECT_LINE_RE, pyproject_pin),
    "package.json": pin_bumps(PACKAGE_JSON_LINE_RE, package_json_pin),
    "go.mod": pin_bumps(GO_MOD_LINE_RE, go_mod_pin),
    "Cargo.toml": pin_bumps(CARGO_LINE_RE, cargo_pin),
}
REQUIREMENTS_TXT_RULE = pin_bumps(REQUIREMENT_LINE_RE, requirements_pin)
REQUIREMENTS_IN_RULE = pin_bumps(PYPROJECT_LINE_RE, requirements_pin)
