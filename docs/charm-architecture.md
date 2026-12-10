# Alloy VM Charm Architecture

## Overview

`alloy-vm-operator` manages a Grafana Alloy machine deployment that can:

- receive machine-local workload telemetry over `machine-observability`
- receive scrape targets over `metrics-endpoint`
- receive manual scrape targets from the `manual-metrics-jobs` config option
- forward metrics over `send-remote-write`
- consume authenticated cloud sink config over `grafana-cloud-config`
- receive logs over `syslog-receiver`
- tail host log files from the `manual-log-files` config option
- forward logs over `send-loki-logs`
- validate and forward v3 Prometheus and Loki alert rules
- publish built-in host disk and memory usage alert rules (opt-out via `enable-host-alarms`)

`src/charm.py` stays orchestration-focused. Alloy service control and file management stay in
[`src/alloy.py`](/home/erik/Loki-project/alloy-vm-operator/src/alloy.py), and Alloy config
assembly stays in
[`src/config_builder.py`](/home/erik/Loki-project/alloy-vm-operator/src/config_builder.py).
Machine-observability payload translation stays in
[`src/machine_observability_sources.py`](/home/erik/dwellir-public/alloy-vm-operator/src/machine_observability_sources.py).

## Metrics Flow

Remote scrape providers publish Prometheus-style jobs through the `prometheus_scrape` relation
contract on `metrics-endpoint`. The charm consumes those jobs and translates the supported subset
into Alloy scrape components before wiring them to each active remote-write endpoint.

Remote-write destinations can come from the plain `send-remote-write` relation
or from `grafana-cloud-config`. The Grafana Cloud path extends the sink model
to include per-signal basic auth credentials and an optional CA bundle, so
Alloy can render authenticated `prometheus.remote_write` endpoints while still
keeping the existing relation contract for plain upstream URLs.

Operators can also define manual non-related scrape jobs through the `manual-metrics-jobs` config
option. Those jobs are parsed by [`src/manual_metrics_jobs.py`](/home/erik/dwellir-public/alloy-vm-operator/src/manual_metrics_jobs.py),
translated into the same `MetricsScrapeJob` model as relation-derived jobs, and merged into the
rendered Alloy config only when a `send-remote-write` endpoint exists.

For shared-machine aggregation, principal charms can instead publish
`machine-observability` payloads. `alloy-vm` requires the v2 or v3 contract with
`source_topology`, translates their telemetry into the same internal
`MetricsScrapeJob` shape, and renders them into the shared remote-write path.

Each `metrics_endpoints[]` entry may carry static `labels`. They are applied to the
series scraped from that endpoint only, never to logs, and the Juju topology labels
(`juju_model`, `juju_model_uuid`, `juju_application`, `juju_unit`, `juju_charm`)
take precedence over them. A principal related over both `metrics-endpoint` and
`machine-observability` is scraped twice.

## Alert-rule flow

V3 artifacts are compressed, checksummed complete desired state. The consumer
applies size/tree/work bounds, injects source topology, then validates PromQL
or LogQL with packaged `cos-tool`. The CLI runs only during reconciliation and
is not part of the Alloy data plane.

Prometheus groups are published on `send-remote-write` and Loki groups on
`send-loki-logs`. With gateways, `mimir-alert-rules` and `loki-alert-rules`
carry them onward separately from gateway routing. A malformed,
future-version, or structurally invalid outer payload retains the whole
leader-shared relation LKG. Within a valid v3 payload, a malformed artifact
retains only its own LKG. Both survive leadership changes. Omission and
relation removal withdraw state. Non-empty v3 rules require model UUID and
application ownership fields, and labels come from the original payload
topology.

Host usage rules are charm-owned rather than artifact-owned. `src/host_alert_rules.py`
builds one static group from the charm's own model UUID and application name, the
topology `discovery.relabel "local_metrics"` stamps on the built-in exporter series.
The leader appends that group after the flattened principal Prometheus groups on
every reconcile, never stores it in the relation LKG cache, and never considers it
in the destination-status check. Principal rules are admitted against the 60 KiB
publication ceiling first; if the host group no longer fits, it is skipped with a
`Host alarms skipped: publish-size` warning. `enable-host-alarms=false` withdraws it.

Dashboards deliberately bypass Alloy and relate directly from each principal
to Grafana using the standard dashboard schema.

By default, Alloy preserves the generated Prometheus job name from the scrape relation. A provider
can optionally publish a per-unit `metrics_job_name` relation key, and Alloy will use that value as
the final metric `job` label only for that unit. This is used by `lxd-host` so the metric `job`
matches LXD's direct Loki `instance` label, which makes Grafana dashboard `19131` work without
extra user configuration.

This override is intentionally opt-in:

- providers that do not publish `metrics_job_name` keep their existing generated job names
- Juju topology labels remain unchanged
- future scrape providers are unaffected unless they explicitly adopt the override field

## Logging Flow

For logs, Alloy can:

- forward local host journald selections from charm config
- accept remote syslog traffic through `syslog-receiver`
- consume related principal workload logs over `machine-observability`
- tail host log files from the `manual-log-files` config option

Outbound Loki sinks can come from `send-loki-logs` or
`grafana-cloud-config`, and when both are present the rendered `loki.write`
block forwards to both destinations. Grafana Cloud Loki uses signal-specific
credentials from the relation when available.

The important topology distinction is:

- host-configured journal capture keeps `alloy-vm` topology
- `machine-observability` log inputs render one `loki.process` per related
  principal and apply that provider's `source_topology`
- `manual-log-files` jobs render one `loki.process` per job, named
  `manual__<job>`, and apply `alloy-vm` topology plus the job's static labels.
  [`src/manual_log_files.py`](../src/manual_log_files.py) parses them into the
  same `LogSourceGroup` model as `machine-observability` log inputs. They render
  only when a Loki endpoint exists.

This is what allows one `alloy-vm` unit to aggregate `op-node` and `op-reth`
on the same machine without collapsing both streams into `alloy-vm` labels.

During `update-status`, the charm probes Grafana Cloud metrics and logs
endpoints and surfaces connectivity failures as a blocked status. Successful
probes clear prior Grafana Cloud connectivity errors on the next status
reconciliation.

## Alloy ownership

Alloy is one machine-wide service, so one unit per machine manages it. The
owner is recorded in `/var/lib/juju-alloy/owner.json`, the same marker
`alloy-sub` uses, under a `flock` on `/var/lib/juju-alloy/lock`
([`src/alloy_ownership.py`](../src/alloy_ownership.py)). `_configure()` claims
the marker before it delegates to `_render_and_apply()`, the only path that
writes the Alloy config and `/etc/default/alloy` and reloads or restarts the
service; the install, start, update-status, and upgrade-charm handlers claim
it directly. A unit that
does not own Alloy, or cannot tell because the probe or the claim failed, is
blocked and changes nothing, but still publishes alert rules and relation
metadata. Units installed before the marker existed claim the Alloy they run
on their first hook after a refresh, without a restart; units installed by
this revision never claim an unmanaged Alloy on their own. The `adopt-alloy`
action hands an unmanaged deb-package Alloy to a unit, preserving its config,
and restores the marker if it fails. On removal, the unit's relation-broken
hooks first re-render the config without the departed relations and reload or
restart Alloy; then, on `stop`, the owner releases the marker and leaves Alloy
running on that config. The next unit on the machine claims the released
marker, writes its own config over whatever the previous manager left on
disk, and then makes sure Alloy is running. If no other unit will manage the machine,
purge the package with `apt-get purge alloy`.

## Operational Notes

- Configuration rendering is idempotent and only reapplies when the rendered Alloy config or Alloy
  runtime arguments change.
- Invalid config is validated before apply and preserved separately for debugging.
- Remote-write gated scraping means metric scrape jobs are only rendered when at least one
  `send-remote-write` endpoint is available, whether those jobs came from relations or manual
  operator config.

## Read-only diagnostics

`print-info` is wired in `src/charm.py`; `src/diagnostics.py` owns the
fixed service/config/journal probes. It uses `alloy.verify_config` for syntax
validation and reads the existing ownership marker without claiming it. It
does not call reconciliation or change workload/unit state. Probe failures
remain explicit in the results; local diagnostics do not establish remote
telemetry delivery. See the README for the result contract and bounds.
