#!/usr/bin/env python3
# Copyright 2026 Erik Lönroth
# See LICENSE file for licensing details.
"""Helpers for manual operator-defined log file jobs."""

from __future__ import annotations

import re
import textwrap
from collections.abc import Mapping

import yaml

from config_builder import FileLogSource, LogSourceGroup, sanitize_component_name

_LABEL_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_RESERVED_LABEL_PREFIX = "juju_"
# The prefix keeps manual job components apart from the systemd-units group
# ("juju") and from machine-observability groups named "<application>_<unit>".
# Juju application names never hold two hyphens in a row, so those names never
# contain "__" and cannot collide with this prefix.
_COMPONENT_PREFIX = "manual__"
_SUPPORTED_FIELDS = {"name", "paths", "exclude", "labels"}


class ManualLogFilesError(ValueError):
    """Raised when manual log file config is malformed.

    The whole config is rejected with a precise operator-facing message instead
    of applying a partial subset.
    """


def parse_manual_log_files(
    raw_config: str,
    *,
    topology_labels: Mapping[str, str],
) -> list[LogSourceGroup]:
    """Parse the manual log files YAML into topology-labeled log source groups."""
    raw_config = textwrap.dedent(raw_config).strip()
    if not raw_config:
        return []

    try:
        parsed = yaml.safe_load(raw_config)
    except yaml.YAMLError as exc:
        raise ManualLogFilesError(f"manual-log-files must be valid YAML: {exc}") from exc

    if parsed is None:
        return []
    if not isinstance(parsed, list):
        raise ManualLogFilesError("manual-log-files must be a YAML list of jobs")

    groups: list[LogSourceGroup] = []
    seen_components: set[str] = set()
    for index, raw_job in enumerate(parsed):
        if not isinstance(raw_job, Mapping):
            raise ManualLogFilesError(f"manual-log-files entry {index + 1} must be a mapping")

        name = _required_name(raw_job)
        component_name = _component_name(name)
        if component_name in seen_components:
            raise ManualLogFilesError(
                f"manual log file job names must be unique; duplicate name '{name}'"
            )
        seen_components.add(component_name)
        groups.append(
            _build_log_source_group(
                name=name,
                component_name=component_name,
                raw_job=raw_job,
                topology_labels=topology_labels,
            )
        )
    return groups


def _build_log_source_group(
    *,
    name: str,
    component_name: str,
    raw_job: Mapping[str, object],
    topology_labels: Mapping[str, str],
) -> LogSourceGroup:
    """Validate one manual job and translate it into the builder model."""
    unsupported_fields = sorted(str(key) for key in set(raw_job) - _SUPPORTED_FIELDS)
    if unsupported_fields:
        raise ManualLogFilesError(
            f"manual log file job '{name}' contains unsupported fields: {unsupported_fields}"
        )

    paths = _parse_paths(name, "paths", raw_job.get("paths"), required=True)
    exclude = _parse_paths(name, "exclude", raw_job.get("exclude"), required=False)
    labels = _parse_labels(name, raw_job.get("labels"))
    return LogSourceGroup(
        component_name=component_name,
        topology_labels={**topology_labels, **labels},
        file_log_sources=[FileLogSource(include=paths, exclude=exclude)],
    )


def _required_name(raw_job: Mapping[str, object]) -> str:
    """Return the required non-empty job name."""
    value = raw_job.get("name")
    if not isinstance(value, str) or not value.strip():
        raise ManualLogFilesError("manual log file job field 'name' must be a non-empty string")
    return value.strip()


def _component_name(name: str) -> str:
    """Return the Alloy component name; names that sanitize alike count as duplicates."""
    return f"{_COMPONENT_PREFIX}{sanitize_component_name(name)}"


def _parse_paths(name: str, field_name: str, raw_paths: object, *, required: bool) -> list[str]:
    """Validate a list of absolute paths or globs."""
    if raw_paths in (None, []) and not required:
        return []
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ManualLogFilesError(
            f"manual log file job '{name}' field '{field_name}' must be a non-empty list"
        )

    paths: list[str] = []
    for index, path in enumerate(raw_paths):
        if not isinstance(path, str) or not path.strip():
            raise ManualLogFilesError(
                f"manual log file job '{name}' {field_name} entry {index + 1} "
                "must be a non-empty string"
            )
        path = path.strip()
        if not path.startswith("/"):
            raise ManualLogFilesError(
                f"manual log file job '{name}' {field_name} entry '{path}' "
                "must be an absolute path"
            )
        if not _valid_glob(path):
            raise ManualLogFilesError(
                f"manual log file job '{name}' {field_name} entry '{path}' "
                "has invalid glob syntax, which Alloy would ignore"
            )
        paths.append(path)
    return paths


def _valid_glob(pattern: str) -> bool:
    """Return True when the classes, braces, and escapes of a glob are well formed.

    Alloy drops a malformed pattern without an error, so a bad exclude would
    ship the files it was meant to skip.
    """
    braces = 0
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 1
            if index == len(pattern):
                return False
        elif char == "[":
            index = _class_end(pattern, index + 1)
            if index < 0:
                return False
        elif char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
            if braces < 0:
                return False
        index += 1
    return braces == 0


def _class_end(pattern: str, index: int) -> int:
    """Return the index of the ']' that closes a class, or -1 if it is empty or unclosed.

    As in Doublestar, a class needs one character after an optional '!' or '^'.
    """
    if index < len(pattern) and pattern[index] in "!^":
        index += 1
    start = index
    while index < len(pattern):
        if pattern[index] == "\\":
            index += 1
        elif pattern[index] == "]":
            return index if index > start else -1
        index += 1
    return -1


def _parse_labels(name: str, raw_labels: object) -> dict[str, str]:
    """Validate static stream labels for one job."""
    if raw_labels in (None, {}):
        return {}
    if not isinstance(raw_labels, Mapping):
        raise ManualLogFilesError(f"manual log file job '{name}' field 'labels' must be a mapping")

    labels: dict[str, str] = {}
    for key, value in raw_labels.items():
        if not isinstance(key, str) or not _LABEL_NAME_PATTERN.fullmatch(key):
            raise ManualLogFilesError(
                f"manual log file job '{name}' label '{key}' is not a valid label name"
            )
        if key.startswith("__"):
            raise ManualLogFilesError(
                f"manual log file job '{name}' label '{key}' must not start with '__'"
            )
        if key.startswith(_RESERVED_LABEL_PREFIX):
            raise ManualLogFilesError(
                f"manual log file job '{name}' labels must not override reserved juju labels"
            )
        if not isinstance(value, str) or not value:
            raise ManualLogFilesError(
                f"manual log file job '{name}' label '{key}' must have a non-empty string value"
            )
        labels[key] = value
    return labels
