# Copyright 2026 Erik Lönroth
# See LICENSE file for licensing details.

import pytest

from config_builder import ConfigBuilder, FileLogSource, LogSourceGroup
from manual_log_files import ManualLogFilesError, parse_manual_log_files

TOPOLOGY = {
    "juju_model": "test-model",
    "juju_model_uuid": "00000000-0000-4000-8000-000000000001",
    "juju_application": "alloy",
    "juju_unit": "alloy/0",
    "juju_charm": "alloy-vm",
}


def _parse(raw: str) -> list[LogSourceGroup]:
    return parse_manual_log_files(raw, topology_labels=TOPOLOGY)


def test_parse_manual_log_files_translates_valid_yaml():
    groups = _parse(
        """
        - name: upgrade-clanker-audit
          paths: ["/var/log/upgrade-clanker/audit.jsonl"]
          exclude: ["/var/log/upgrade-clanker/*.gz"]
          labels:
            service: upgrade-clanker
            log_source: audit
        """
    )

    assert groups == [
        LogSourceGroup(
            component_name="manual__upgrade_clanker_audit",
            topology_labels={
                **TOPOLOGY,
                "service": "upgrade-clanker",
                "log_source": "audit",
            },
            file_log_sources=[
                FileLogSource(
                    include=["/var/log/upgrade-clanker/audit.jsonl"],
                    exclude=["/var/log/upgrade-clanker/*.gz"],
                )
            ],
        )
    ]


@pytest.mark.parametrize("raw", ["", "   ", "null"])
def test_parse_manual_log_files_accepts_empty_config(raw):
    assert _parse(raw) == []


def test_parse_manual_log_files_without_labels_keeps_topology_only():
    groups = _parse("- name: app\n  paths: [/var/log/app/*.log]\n")

    assert groups[0].topology_labels == TOPOLOGY
    assert groups[0].file_log_sources[0].exclude == []


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("- name: [", "manual-log-files must be valid YAML"),
        ("name: app", "manual-log-files must be a YAML list of jobs"),
        ("- app", "manual-log-files entry 1 must be a mapping"),
        (
            "- name: ''\n  paths: [/var/log/a.log]",
            "manual log file job field 'name' must be a non-empty string",
        ),
        (
            "- paths: [/var/log/a.log]",
            "manual log file job field 'name' must be a non-empty string",
        ),
        (
            "- name: app\n  paths: [/var/log/a.log]\n- name: app\n  paths: [/var/log/b.log]",
            "duplicate name 'app'",
        ),
        (
            "- name: my-app\n  paths: [/var/log/a.log]\n- name: my_app\n  paths: [/var/log/b.log]",
            "duplicate name 'my_app'",
        ),
        ("- name: app", "manual log file job 'app' field 'paths' must be a non-empty list"),
        ("- name: app\n  paths: []", "field 'paths' must be a non-empty list"),
        (
            "- name: app\n  paths: [var/log/a.log]",
            "paths entry 'var/log/a.log' must be an absolute path",
        ),
        (
            "- name: app\n  paths: [/var/log/*.log]\n  exclude: ['*.gz']",
            r"exclude entry '\*.gz' must be an absolute path",
        ),
        ("- name: app\n  paths: [/var/log/a.log]\n  exclude: /x", "field 'exclude' must be"),
        (
            "- name: app\n  paths: [/var/log/a.log]\n  format: json",
            r"contains unsupported fields: \['format'\]",
        ),
        ("- name: app\n  paths: [/var/log/a.log]\n  labels: [a]", "'labels' must be a mapping"),
        (
            "- name: app\n  paths: [/var/log/a.log]\n  true: 1\n  extra: {}",
            r"contains unsupported fields: \['True', 'extra'\]",
        ),
        (
            "- name: app\n  paths: [/var/log/*.log]\n  exclude: ['/var/log/[ab.log']",
            r"exclude entry '/var/log/\[ab.log' has invalid glob syntax",
        ),
        (
            "- name: app\n  paths: ['/var/log/{a,b.log']",
            r"paths entry '/var/log/\{a,b.log' has invalid glob syntax",
        ),
        (
            "- name: app\n  paths: [/var/log/*.log]\n  exclude: ['/var/log/[!].log']",
            r"exclude entry '/var/log/\[!\]\.log' has invalid glob syntax",
        ),
        (
            "- name: app\n  paths: [/var/log/*.log]\n  exclude: ['/var/log/[].log']",
            r"exclude entry '/var/log/\[\]\.log' has invalid glob syntax",
        ),
        (
            "- name: app\n  paths: ['/var/log/a}.log']",
            r"paths entry '/var/log/a\}\.log' has invalid glob syntax",
        ),
        (
            "- name: app\n  paths: ['/var/log/a.log\\']",
            r"paths entry '/var/log/a\.log\\' has invalid glob syntax",
        ),
    ],
)
def test_parse_manual_log_files_rejects_invalid_config(raw, message):
    with pytest.raises(ManualLogFilesError, match=message):
        _parse(raw)


@pytest.mark.parametrize(
    ("label", "message"),
    [
        ("1service", "label '1service' is not a valid label name"),
        ("log-source", "label 'log-source' is not a valid label name"),
        ("__path__", "label '__path__' must not start with '__'"),
        ("juju_model", "labels must not override reserved juju labels"),
    ],
)
def test_parse_manual_log_files_rejects_invalid_label_names(label, message):
    with pytest.raises(ManualLogFilesError, match=message):
        _parse(f"- name: app\n  paths: [/var/log/a.log]\n  labels:\n    {label}: x\n")


@pytest.mark.parametrize("value", ["''", "1", "[a]"])
def test_parse_manual_log_files_rejects_non_string_label_values(value):
    with pytest.raises(ManualLogFilesError, match="must have a non-empty string value"):
        _parse(f"- name: app\n  paths: [/var/log/a.log]\n  labels:\n    service: {value}\n")


def _build(groups: list[LogSourceGroup], *, loki: bool = True) -> str:
    return ConfigBuilder(
        loki_endpoints=["http://loki:3100/loki/api/v1/push"] if loki else [],
        remote_write_endpoints=[],
        metrics_scrape_jobs=[],
        systemd_units=[],
        journal_kernel=False,
        journal_match_expressions=[],
        topology_labels=TOPOLOGY,
        log_source_groups=groups,
    ).build()


def test_manual_log_files_render_file_source_processor_and_writer():
    rendered = _build(
        _parse(
            """
            - name: upgrade-clanker-audit
              paths: ["/var/log/upgrade-clanker/audit.jsonl"]
              labels:
                service: upgrade-clanker
                log_source: audit
            """
        )
    )

    expected = "\n".join(
        [
            'loki.process "manual__upgrade_clanker_audit" {',
            "  stage.static_labels {",
            "    values = {",
            '      juju_application = "alloy",',
            '      juju_charm = "alloy-vm",',
            '      juju_model = "test-model",',
            '      juju_model_uuid = "00000000-0000-4000-8000-000000000001",',
            '      juju_unit = "alloy/0",',
            '      log_source = "audit",',
            '      service = "upgrade-clanker",',
            "    }",
            "  }",
            "  forward_to = [loki.write.main.receiver]",
            "}",
            "",
            'local.file_match "manual__upgrade_clanker_audit_filelogs" {',
            "  path_targets = [",
            "    {",
            '      __path__ = "/var/log/upgrade-clanker/audit.jsonl",',
            "    },",
            "  ]",
            "}",
            "",
            'loki.source.file "manual__upgrade_clanker_audit_filelogs" {',
            "  targets    = local.file_match.manual__upgrade_clanker_audit_filelogs.targets",
            "  forward_to = [loki.process.manual__upgrade_clanker_audit.receiver]",
            "}",
        ]
    )
    assert expected in rendered
    assert 'loki.write "main" {' in rendered


def test_manual_log_files_render_each_path_and_join_excludes_into_one_glob():
    rendered = _build(
        _parse(
            """
            - name: app
              paths: [/var/log/app/*.log, /srv/app/logs/*.log]
              exclude: [/var/log/app/debug.log, /srv/app/logs/trace.log]
            """
        )
    )

    exclude = '__path_exclude__ = "{/var/log/app/debug.log,/srv/app/logs/trace.log}",'
    assert rendered.count(exclude) == 2
    assert '__path__ = "/var/log/app/*.log",' in rendered
    assert '__path__ = "/srv/app/logs/*.log",' in rendered


@pytest.mark.parametrize(
    "path",
    [
        "/var/log/[ab].log",
        "/var/log/[!a].log",
        "/var/log/[^a-c].log",
        "/var/log/{a,b}.log",
        "/var/log/{a,{b,c}}/*.log",
        "/var/log/a\\[.log",
    ],
)
def test_parse_manual_log_files_accepts_valid_globs(path):
    (group,) = _parse(f"- name: app\n  paths: ['{path}']\n")
    assert group.file_log_sources[0].include == [path]


def test_manual_component_names_cannot_collide_with_related_units():
    (group,) = _parse("- name: audit-0\n  paths: [/var/log/a.log]\n")
    # A related unit manual-audit/0 renders as "manual_audit_0".
    assert group.component_name == "manual__audit_0"
