# CNPGInstanceRestarted

A Postgres container in the `postgres` namespace died and came back _in place_, with a non-zero exit code. A planned
switchover also restarts the old primary's container, but that one exits 0 and doesn't alert. So if this fired,
something killed it.

If it was a primary, every client lost its connections at once. Apps on that cluster probably logged a pile of
connection errors, some restarted, and anything that was mid-write may have been left half-done.

What lives where:

- `prod`: almost everything, via `prod-pooler-rw`
- `immich`: immich, bookorbit and hindsight (they need pgvector/vchord)

## First checks

Which pod, and is it the primary now? A failover means the old primary is the one that restarted.

```sh
kubectl -n postgres get cluster
kubectl -n postgres get pod <pod> -o jsonpath='{.status.containerStatuses[?(@.name=="postgres")].lastState}'
```

Did the operator fail it over? `Cannot extract Pod status` followed by `Current primary isn't healthy, initiating a
failover` means the instance manager stopped answering, and CNPG gave up on it:

```sh
mise run logs '_time:1h kubernetes.pod_namespace:cnpg-system (failover OR "Cannot extract" OR unhealthy) | keep _time, _msg | sort by (_time) | limit 50'
```

Was it starved? Look at the 10 minutes before the restart. CPU pinned at the limit with a high throttled ratio, or
working set sitting at the memory limit, will stall the instance manager long before anything gets OOM-killed:

```sh
S=https://metrics.cmdcentral.xyz
promtool query range --start=<t-10m> --end=<t> --step=30s $S \
  'sum(rate(container_cpu_cfs_throttled_periods_total{namespace="postgres",pod="<pod>",container="postgres"}[1m])) / sum(rate(container_cpu_cfs_periods_total{namespace="postgres",pod="<pod>",container="postgres"}[1m]))'
promtool query range --start=<t-10m> --end=<t> --step=30s $S \
  'max(container_memory_working_set_bytes{namespace="postgres",pod="<pod>",container="postgres"}) / 1048576'
```

Was it _actually_ an OOM kill? Exit code 137 only means SIGKILL. A real OOM shows up as reason `OOMKilled`, a bump in
`container_oom_events_total`, or a bump in `node_vmstat_oom_kill` on the node. If all three are flat, it wasn't the
kernel. Assuming otherwise is exactly how the first diagnosis of the 2026-12-17 failover went wrong.

Then check what's running on the new primary, in case whatever caused it is still going:

```sh
P=$(kubectl -n postgres get cluster <cluster> -o jsonpath='{.status.currentPrimary}')
kubectl -n postgres exec $P -c postgres -- psql -X -c "select datname, usename, state, now()-query_start as running, left(query, 60) as query from pg_stat_activity where state <> 'idle' and pid <> pg_backend_pid() order by running desc nulls last limit 10"
```

Did a node just get drained or rebooted? CNPG moves the primary off a draining node, and that's normally about 15
seconds of downtime. If it took longer, check that the operator and the `barman-cloud` plugin were both up, because the
`-rw` service doesn't move without them:

```sh
mise run logs '_time:2h kubernetes.pod_name:kured* (Draining OR Uncordoning) | keep _time, _msg | sort by (_time)'
mise run logs '_time:2h kubernetes.pod_name:cnpg-controller-manager* ("triggering a switchover" OR "Setting primary label" OR "Error loading plugins") | keep _time, _msg | sort by (_time) | limit 50'
kubectl -n cnpg-system get pods -o wide
```

## Known causes

### Immich's nightly integrity job (immich cluster, ~03:30 UTC / 21:30 Chicago)

Immich's `IntegrityService` runs at 03:00 UTC. Around 03:28 it starts checking files for "untracked" status in batches of
10,000, and that hammers the database. On 2026-12-16 and 2026-12-17 it pushed the immich primary into its 600m CPU
limit with memory at its 768Mi ceiling, and CNPG failed it over both nights. The cluster now gets 1 CPU and 1536Mi
(`apps/postgres/app.ts`), with a comment saying why.

If it comes back, the job's still the first suspect. Check whether `IntegrityService` was logging at the time:

```sh
mise run logs '_time:[<t-15m>, <t>] kubernetes.pod_namespace:immich IntegrityService | stats by (_time:1m) count() as n'
```

The fix is more headroom in `apps/postgres/app.ts`. Heads up: the immich cluster's `primaryUpdateMethod` is `restart`,
so changing its resources restarts the primary in place, and that's about two minutes of downtime for immich,
bookorbit and hindsight. Prod uses `switchover` and only blips.

## Cleaning up after it

Apps mostly reconnect on their own. The thing to look for is work that got interrupted halfway.

### Immich: background jobs stop

After an immich failover, `immich-microservices` can hang on its dead connection pool and quietly stop every job
queue. `ImmichWorkerStalled` pages about 45 minutes later. If you're already here, you can skip the wait: see
[ImmichWorkerStalled](ImmichWorkerStalled.md) to confirm it and fix it with one pod delete.

### BookOrbit: a book shows up but won't send or open

If BookOrbit was filing a book from its Book Dock when the database dropped, you get a book record pointing at a file
that was never moved into the library. Sending it fails with `ENOENT: no such file or directory, realpath '/books/...'`,
and the file is still sitting in `/data/book-dock/` inside the pod. Its request stays stuck at `importing`.

All of this goes through the API with a temporary key (Settings, API keys). It needs Delete books, Book Dock access and
Library upload, plus Manage book requests for the last step. Revoke it when you're done.

```sh
K=<key>; B=https://ebooks.cmdcentral.xyz/api/v1
# 1. delete the orphaned record (its file is already gone, so nothing else is removed)
curl -X DELETE -H "X-Api-Key: $K" -H 'Content-Type: application/json' -d '{"bookIds":[<book id>]}' $B/books
# 2. find the dock file; its id is *not* the dockFileId in the logs
curl -H "X-Api-Key: $K" $B/book-dock/files
# 3. use the metadata BookOrbit already fetched, or the book loses its series folder
curl -X POST -H "X-Api-Key: $K" -H 'Content-Type: application/json' -d '{"fileIds":[<dock id>]}' $B/book-dock/files/apply-fetched
# 4. preview, check newName is where you expect, then file it (library 1 / folder 1 is Ebooks)
curl -X POST -H "X-Api-Key: $K" -H 'Content-Type: application/json' -d '{"fileIds":[<dock id>],"defaultLibraryId":1,"defaultFolderId":1}' $B/book-dock/finalize/preview
curl -X POST -H "X-Api-Key: $K" -H 'Content-Type: application/json' -d '{"fileIds":[<dock id>],"defaultLibraryId":1,"defaultFolderId":1}' $B/book-dock/finalize
# 5. close out the stuck request against the new book id
curl -X POST -H "X-Api-Key: $K" -H 'Content-Type: application/json' -d '{"matchedBookId":<new book id>}' $B/admin/book-requests/<request id>/fulfill
```

The full investigation, red herrings and all, is in `slopdocs/bugs/20261217-immich-cnpg-failover.md`.

_Drafted by Claude from the 2026-12-17 investigation._
