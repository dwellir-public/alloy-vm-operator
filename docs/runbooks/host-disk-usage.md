# Runbook: host disk usage

This runbook is for the `HostDiskUsageWarning` and `HostDiskUsageCritical` alerts that the
`alloy-vm` charm publishes. Each alert links here through its `runbook_url` annotation.

The page is generic. It applies to whatever workload runs on the host and leaves
workload-specific recovery to the owner of that workload.

## What the alerts mean

Both rules evaluate the same value for every filesystem on the host:

```text
100 * (1 - node_filesystem_avail_bytes / node_filesystem_size_bytes)
```

| Alert | Fires when | Severity |
| --- | --- | --- |
| `HostDiskUsageWarning` | the value stays above 80 for 5 minutes | `warning` |
| `HostDiskUsageCritical` | the value stays above 90 for 5 minutes | `critical` |

Above 90% both alerts fire for the same filesystem. Treat them as one incident at the critical
severity.

`alloy-vm` is a principal charm, so the alerts carry the `alloy-vm` application's own Juju
topology, for example `juju_application="alloy-vm"` and `juju_unit="alloy-vm/3"`. The workload
is whatever else runs on the same machine.

The rules are defined in [`src/host_alert_rules.py`](../../src/host_alert_rules.py). They reach
the metrics backend over the `send-remote-write` relation, and that backend's ruler evaluates
them. Host metrics are scraped every 60 seconds, so expect a notification 7 to 8 minutes after a
filesystem crosses a threshold.

The rules skip the filesystem types `tmpfs`, `devtmpfs`, `overlay`, `squashfs`, `iso9660`, and
`ramfs`, and every mount under `/snap`.

### What the alerts do not tell you

- They do not show the growth rate, the cause, or the impact. A volume that sits at 85% and does
  not grow fires the same warning as one that fills in an hour.
- `node_filesystem_avail_bytes` excludes blocks reserved for root. On ext4 the default reserve is
  5%, so `df` can show lower usage than the alert.
- In an LXD container whose root is a directory on the host, the series reports the host's
  filesystem. Several units on one host then alert together, and the space may be consumed
  outside the alerting unit.
- The rules measure bytes only. They do not detect inode exhaustion or a read-only filesystem.
- Silence is not evidence of free space. The rules cannot fire when Alloy is stopped, when
  `enable-host-alarms` is `false`, or when the metrics backend that evaluates them is unavailable.
  A host whose root filesystem is already full may be unable to send metrics at all.

## Impact

When a filesystem fills, writes to it fail:

- A full data volume stops the workload that writes to it. Databases and write-ahead logs can
  stop accepting writes, crash, or be left corrupt. A service can keep answering its health check
  while every write fails.
- A full root filesystem can stop the Juju agent, journald, package updates, and Alloy itself.

The warning gives time to plan. On the critical alert, estimate the time to full before anything
else.

## Before you start

Everything under Triage and Diagnosis is read-only. Do not delete files, vacuum journals,
restart services, or change Juju configuration until the cause is classified.

The alert labels give `juju_model`, `juju_model_uuid`, `juju_application`, `juju_unit`,
`instance`, `mountpoint`, `device`, and `fstype`. They do not name the Juju controller. If you
run several controllers, find the right one from the model UUID:

```bash
MODEL_UUID=<juju_model_uuid from the alert>
for c in $(juju controllers --format=json | jq -r '.controllers | keys[]'); do
  timeout 20 juju models -c "$c" --format=json 2>/dev/null \
    | jq -r --arg u "$MODEL_UUID" --arg c "$c" '.models[] | select(."model-uuid" == $u) | "\($c):\(.name)"'
done
```

Exactly one line should print. Use it as `MODEL`. If none or several print, stop and resolve the
identity first; do not guess the controller from the model name.

Set `UNIT` to the alert's `juju_unit` label and `MOUNTPOINT` to its `mountpoint` label.
`UNIT` is the `alloy-vm` unit; any unit on the same machine reaches the same filesystem.
Confirm the machine in `juju status`; its hostname should match the `instance` label.

## Triage

1. **What fired?** Record the alert name, severity, start time, and labels.
2. **How full is it now?**

   ```bash
   juju exec -m "$MODEL" --unit "$UNIT" -- df -B1 --output=source,fstype,size,used,avail,pcent,target "$MOUNTPOINT"
   ```

3. **How fast is it growing?** Run the same `df` command again after 10 minutes and calculate
   bytes per hour from the change in `avail`. Alternatively, query the metrics backend:

   ```text
   -deriv(node_filesystem_avail_bytes{juju_model_uuid="<uuid>", instance="<instance>", mountpoint="<mountpoint>"}[6h]) * 3600
   ```

   Divide `avail` by the hourly rate to estimate the hours to full. If the rate is zero or
   negative, the usage is stable.
4. **What runs on the host, and is it serving?** Note the workload that writes to the
   filesystem, whether it serves traffic, and how many healthy members of its service remain.

## Diagnosis

Find the largest consumers. Run at low I/O priority and stop after 10 minutes:

```bash
juju exec -m "$MODEL" --unit "$UNIT" -- \
  timeout 600 nice -n 19 ionice -c 3 du -xh --max-depth=2 "$MOUNTPOINT" 2>/dev/null | sort -h | tail -25
```

`-x` keeps `du` on one filesystem. If the command times out, treat the partial result as
inconclusive.

Check the common causes:

```bash
juju exec -m "$MODEL" --unit "$UNIT" -- journalctl --disk-usage
juju exec -m "$MODEL" --unit "$UNIT" -- sh -c 'lsof -nP +L1 2>/dev/null | head -50'
juju exec -m "$MODEL" --unit "$UNIT" -- findmnt -no SOURCE,FSTYPE,OPTIONS "$MOUNTPOINT"
juju exec -m "$MODEL" --unit "$UNIT" -- systemd-detect-virt
```

- `journalctl --disk-usage` shows the journal size. It matters on the root filesystem.
- `lsof +L1` lists deleted files that a process still holds open. Their space returns only when
  the process closes them.
- `findmnt` and `systemd-detect-virt` show whether the unit is an LXD container on storage shared
  with its host. If it is, repeat the `du` check on the host and on the other containers.

Use the first row that matches:

| Evidence | Cause | Next step |
| --- | --- | --- |
| Usage is below the threshold in two `df` readings 10 minutes apart | Transient or already recovered | Watch until the alert clears. Change nothing. |
| The filesystem is shared with the LXD host, and the space is consumed outside this unit | Shared storage | Take the readings from each container to the owner of the host. |
| The workload's own data dominates `du`, and growth matches its normal rate | Expected data growth | Plan capacity with the workload owner: retention, pruning, expansion, or migration. |
| The workload's own data dominates `du`, and growth is far above its normal rate | Abnormal workload growth | Take the `du` output and the growth rate to the workload owner at once. |
| Archives, downloads, old snapshots, or old database copies dominate `du` | Leftover files | Delete the exact paths once you have confirmed each is safe to remove. |
| Logs or the journal dominate `du` on the root filesystem | Log growth | Vacuum the journal or clean up logs, and find the noisy unit. |
| `lsof +L1` shows large deleted files that are still open | Held deleted files | Restart the holding service. Check serving capacity first. |
| Growth is fast and no row above explains it | Unexplained growth | Escalate with the `du` output and the growth rate. |

## Recovery

Follow your own change and approval process for every write. Whatever that process is:

- Never delete a workload's database, write-ahead log, or block files by hand. Manual deletion
  can corrupt the workload's data. Use the workload's own retention or pruning mechanism.
- Never use a wildcard that can match live workload data.
- Do not restart or change the last healthy member of a service without a plan for the outage.
- Change one host at a time and confirm the gain with `df` before continuing.

Vacuum the systemd journal:

```bash
juju exec -m "$MODEL" --unit "$UNIT" -- journalctl --vacuum-size=<size, for example 1G>
```

`journalctl --disk-usage` should report the new size and `df` should show more available space.
If `df` shows no gain, the journal was not the cause.

Retention changes, pruning, storage expansion, and migration belong to the owner of the
workload. Bring the hours-to-full estimate and the `du` output.

## Verification

The alert clearing by itself is not proof of recovery. Check that:

- two `df` readings at least 30 minutes apart show usage below 80%, or usage between 80% and 90%
  is covered by a capacity plan with a date;
- the growth rate is known, and the hours-to-full estimate exceeds the time to any planned
  capacity change;
- the workload on the host is healthy by its own health check, and a write to the filesystem
  succeeds;
- both alerts stay clear for at least 10 minutes after the fix.

## Silencing

Silence only during a planned capacity change. Scope the silence to the alert name and the exact
`juju_model_uuid`, `instance`, and `mountpoint` labels. Above 90%, silence both alert names. Set
an expiry that matches the planned change and remove the silence after verification.

## Turning the alerts off

The rules are published by default. Withdraw them with:

```bash
juju config alloy-vm enable-host-alarms=false
```
