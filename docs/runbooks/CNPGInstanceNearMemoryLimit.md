# CNPGInstanceNearMemoryLimit

A Postgres instance has spent five minutes above 90% of its memory limit. Nothing's broken yet. This is the warning
for [CNPGInstanceRestarted](CNPGInstanceRestarted.md): an instance pinned at its ceiling spends its time reclaiming
memory, and if that drags on, CNPG stops getting answers from it and fails it over.

Working set counts recently used page cache as well as Postgres's own memory, so 90% isn't "about to OOM". But it's
the same number that sat at 90-98% on the immich cluster for weeks before it finally fell over.

## First checks

Is it a nightly peak or a climbing baseline? Pull the last week:

```sh
S=https://metrics.cmdcentral.xyz
promtool query range --start=$(date -u -v-7d +%FT%TZ) --end=$(date -u +%FT%TZ) --step=1h $S \
  'max by (pod) (max_over_time(container_memory_working_set_bytes{namespace="postgres",container="postgres"}[1h])) / 1048576'
```

A spike at the same hour every night points at a scheduled job. A floor that keeps creeping up points at growth: more
data, more connections, a new app moved onto the cluster.

Check CPU at the same time. On the immich cluster the two went together, and the CPU throttling did as much damage as
the memory:

```sh
promtool query range --start=<t-30m> --end=<t> --step=1m $S \
  'sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{namespace="postgres",container="postgres"}[5m])) / sum by (pod) (rate(container_cpu_cfs_periods_total{namespace="postgres",container="postgres"}[5m]))'
```

What's running on the primary right now?

```sh
P=$(kubectl -n postgres get cluster <cluster> -o jsonpath='{.status.currentPrimary}')
kubectl -n postgres exec $P -c postgres -- psql -X -c "select datname, usename, state, now()-query_start as running, left(query, 60) as query from pg_stat_activity where state <> 'idle' and pid <> pg_backend_pid() order by running desc nulls last limit 10"
```

## Known causes

### Immich's nightly integrity job (immich cluster, ~03:30 UTC / 21:30 Chicago)

Same culprit as the 2026-12-16/17 failovers. See
[CNPGInstanceRestarted](CNPGInstanceRestarted.md#immichs-nightly-integrity-job-immich-cluster-0330-utc--2130-chicago).
The backtest at the old 768Mi limit had this alert firing on Dec 1, Dec 8 and Dec 14, days before the first failover.

## The fix

Give it more room in `apps/postgres/app.ts` (`resources` on the cluster). Both clusters use request = limit
(Guaranteed QoS), so raise both together, and check the nodes it lands on have room:

```sh
kubectl describe node <node> | grep -A6 'Allocated resources'
```

Changing resources rolls the cluster. On `immich` that restarts the primary in place, about two minutes of downtime for
immich, bookorbit and hindsight, so don't do it while someone's in the middle of something. `prod` switches over and
only blips.

_Drafted by Claude from the 2026-12-17 investigation._
