---
name: energy
description: Household electricity usage and cost history, and the health of the homelab's Proxmox VMs, ZFS pools, snapshots and backups. Use for "how much power did we use", "what will the electric bill be", "is that VM up", "is the pool healthy", "did the backups run".
---

# Energy and backups

Everything here is read-only and goes through `$HOMELAB`. A 403 means it isn't allowed: stop, don't look for another way. A 503 means it isn't configured: say so. Don't use `python3 -c` or heredocs.

## Electricity

```sh
curl -sS -X POST "$HOMELAB/do/energy_usage" -H 'Content-Type: application/json' \
  -d '{"granularity":"daily","start":"2026-09-01","end":"2026-09-30"}' | jq '{data_through, totals, rows}'
```

`granularity`, `start` and `end` are all required, dates are inclusive, and there are no other arguments.

| granularity | longest range | rows |
| --- | --- | --- |
| `hourly` | 7 days | `date`, `hour` (local, 13 means 1-2pm), `kwh`, costs |
| `daily` | 92 days | `date`, `kwh`, costs |
| `monthly` | 1100 days | `month`, `days_with_data`, `kwh`, costs; calendar months, cut to the range asked |
| `billing` | 1100 days | utility billing periods overlapping the range: `kwh`, `amount_usd`, `modelled_total_usd` per rate plan |

- The utility publishes about 4 days late, so there is no "today" or "yesterday". Always check `data_through` and say when the answer stops there. For live draw, see the UPS or Home Assistant instead, and say that isn't the whole house.
- `amount_usd` is what was actually billed. `billed_cost_usd` spreads a bill evenly over its kWh, so it is exact for a whole period and only indicative for an hour or day. It is null until that day has been billed: don't treat null as zero.
- `rd1_energy_usd` is a model of the current time-of-use plan's per-kWh charges only, with no demand or daily customer charge, so it is lower than a bill. It also prices history from before that plan applied.
- `modelled_total_usd` compares plans (`RD1` is the current one) including demand and customer charges. It is an estimate.
- A billing period covers the day after `period_start` through `period_end`. A forecast of the next bill is a guess from recent days; label it as one.

## Proxmox

```sh
m() { curl -sSG "$HOMELAB/metrics/api/v1/query" --data-urlencode "query=$1" | jq -c '.data.result[] | [.metric, .value[1]]'; }
m 'pve_up * on(id) group_left(name, node, type) pve_guest_info{template="0"}'   # 1 running, 0 stopped
m 'pve_up{id=~"node/.*"}'
m 'pve_cpu_usage_ratio{id="qemu/<vmid>"}'
m 'pve_memory_usage_bytes / pve_memory_size_bytes'
m 'pve_disk_usage_bytes{id=~"storage/.*"} / pve_disk_size_bytes{id=~"storage/.*"}'
m 'ceph_health_status'                                                         # 0 ok, 1 warn, 2 error
```

A stopped guest isn't necessarily a fault. For what happened to one, search the hypervisor's logs.

## ZFS and snapshots

```sh
m 'node_zfs_zpool_state{state!="online"} == 1'                   # empty means every pool is online
m 'node_filesystem_avail_bytes{fstype="zfs", mountpoint=~"/[^/]+"}'   # free space per pool
```

There are no snapshot metrics. Snapshots on the NAS are taken by sanoid, and pool errors are reported by `zed`, so read the logs:

```sh
logs() { curl -sSG "$HOMELAB/logs/select/logsql/query" --data-urlencode "query=$1" -d limit="${2:-30}" | jq -r '[._time, .hostname, ._msg] | @tsv'; }
logs '_time:2d SYSLOG_IDENTIFIER:sanoid "taking snapshot"'
logs '_time:7d SYSLOG_IDENTIFIER:sanoid (ERROR OR CRITICAL)'
logs '_time:30d SYSLOG_IDENTIFIER:zed'
```

A log search shows what was reported, not which snapshots exist now. You can't list, restore or delete snapshots.

## Backups

"Is everything backed up?" covers several separate systems. Check each one that applies and name any you didn't.

VM and container backups (Proxmox to PBS):

```sh
m 'pve_not_backed_up_info'                                       # guests in no backup job
logs '_time:36h SYSLOG_IDENTIFIER:pvescheduler ("Finished Backup" OR ERROR OR "Backup job")' 100
```

Hosts that push their own files to PBS, plus OpenBao snapshots:

```sh
m 'pbs_backup_last_run_success'                                  # 1 ok
m '(time() - pbs_backup_last_success_timestamp_seconds) / 3600'  # hours ago
m '(time() - openbao_snapshot_last_success_timestamp_seconds) / 3600'
```

Kubernetes volumes (Velero):

```sh
m '(time() - velero_backup_last_successful_timestamp{schedule!=""}) / 3600'
kubectl -n velero get backups.velero.io -o json | jq -r '.items | sort_by(.metadata.creationTimestamp) | .[-8:][] | [.metadata.name, .status.phase, .status.errors // 0, .status.warnings // 0] | @tsv'
```

Daily schedules are stale after 2 days, weekly ones after 8. `PartiallyFailed` is not a success.

Postgres (CNPG):

```sh
m 'max by (job) ((time() - barman_cloud_cloudnative_pg_io_last_available_backup_timestamp) / 3600)'
kubectl -n postgres get backups.postgresql.cnpg.io --sort-by=.metadata.creationTimestamp | tail -6
```

Use the `barman_cloud_*` metrics. The `cnpg_collector_*backup*` ones read 0 here and mean nothing.

An empty result is "no data", not "fine". A backup having run doesn't show that it restores.
