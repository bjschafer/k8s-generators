# immich CNPG primary failed over two nights running (2026-12-16, 2026-12-17)

Human runbooks: `docs/runbooks/CNPGInstanceRestarted.md`, `docs/runbooks/CNPGInstanceNearMemoryLimit.md`.
This file is the investigation record.

## Symptom
- Reported as "bookorbit restarted twice, dad saw an error". BookOrbit pod `bookorbit-89fddd56b-cfs2k`: 2 restarts,
  both 2026-12-17 ~03:31:5x and 03:32:03 UTC. Restart 1: liveness `/api/v1/health` timeout. Restart 2: startup
  migration `installPostgresExtensions` -> pg-pool `Connection terminated due to connection timeout`, exit 1.
- User-facing error: `email.send` (send-to-device) of "Lords of the North" -> `ENOENT ... realpath
  '/books/Bernard Cornwell/The Last Kingdom/03. Lords of the North (2007)/...epub'`.
- Nothing paged.

## Root cause
- BookOrbit's DB is on the `immich` CNPG cluster (with `immich`, `hindsight`, `app`), not prod.
- Immich `IntegrityService` (immich-microservices) runs 03:00 UTC daily. ~03:28 it enters the "check if untracked"
  phase, 10k-file batches. Primary CPU went 0.04 -> 0.56 of a 600m limit, CFS throttled ratio 0.04 -> 0.65; working
  set 460 -> 732Mi of 768Mi; memory PSI rising.
- 03:31:38 cnpg operator: `Cannot extract Pod status` -> `Current primary isn't healthy, initiating a failover`.
  03:31:40 immich-1 postgres container exit 137, reason `Error`. immich-2 promoted 03:32:01 (timeline 8).
- 2026-12-16 same window, immich-2 was primary: `readiness probe using cached cluster definition due to API server
  connectivity issue` -> `Primary should step down` -> `Primary lease about to expire with PostgreSQL still running,
  forcing a stop`. Memory peak 769.2M. Old BookOrbit pod restarted then too.
- Dad's three book requests (embeddings, recommendations, dock finalize) were concurrent load on 12-17 but not the
  cause: 12-16 had no BookOrbit activity.

## Red herrings
- **"OOM kill"**: first report to the user said OOM. Wrong. `node_vmstat_oom_kill` flat on every node, cadvisor
  `container_oom_events_total` 0, reason `Error` not `OOMKilled`. systemd scope "782.3M memory peak" looked like it was
  over the limit, but that's not proof of a kernel OOM. It was CPU and memory starvation of the instance manager.
- **16:26 UTC restart**: `changes(kube_pod_container_status_restarts_total[1m]) > 0` showed a hit at the moment the
  new pod's series appeared (pod created 16:25:31, the 3.13.0 rollout). Raw counter was 0 until 03:31. Artifact.
- **Both restarts tonight**: the counter went 0->1->2 within 03:31:45-03:32:15.
- Kernel logs aren't shipped to VictoriaLogs (only one unrelated `tpm` line for `SYSLOG_IDENTIFIER:kernel`), so don't
  expect to find OOM-killer lines there. Use the metrics.
- `container_cpu_usage` alone looked fine (0.56); the throttled-periods ratio is what showed starvation.

## Data damage
- BookOrbit was mid `book_dock.finalize` for dock unit 74 (request 73) at 03:31:40. Book row 1001 had been created with
  file path set, file never moved into `/books`, and `book_dock.finalize_rollback` failed (DB gone). Scanner then
  saw a delete event for the target path. File stayed in `/data/book-dock/request-73-Lords of the North.epub`.
- Repaired via API, sequence in the runbook. Gotchas: dock file id was 105, not the `dockFileId=74` in logs;
  `defaultLibraryId` and `defaultFolderId` must be passed together; `selectedMetadata` was null so without
  `apply-fetched` the destination lost the series folder (`Bernard Cornwell/Lords of the North (2006)/`); after
  finalize the request stayed `importing` until `POST /admin/book-requests/73/fulfill {matchedBookId:1032}`.
  New book id 1032.

## Why nothing paged
- Database group rules all `for: 5m`; failover finished in ~20s.
- `KubernetesContainerOomKilled` needs reason OOMKilled.
- `HostOomKillDetected` excludes `job="node-exporter"`, which is all 7 k8s nodes. Irrelevant here (no OOM) but it's a
  real blind spot if a node-level OOM ever happens.
- `KubernetesPodCrashLooping` needs >3 in 15m (BookOrbit had 2); `DeploymentReplicasUnavailable` 15m;
  `KubernetesPodCpuThrottling` 30m.

## Fixes
- `010bf340` memory 768Mi -> 1536Mi; `3976fdb2` CPU 600m -> 1 (matches prod). Request = limit kept.
  immich `primaryUpdateMethod: restart` so the rollout cost ~2 min downtime (BookOrbit logged pool errors 03:49-03:51,
  no restart).
- `8d34f55d` alerts: `CNPGInstanceRestarted` (in-place restart counter, `for: 0m`) and `CNPGInstanceNearMemoryLimit`
  (>0.9 of limit for 5m). Backtests: restart rule hits both incidents and ~7 events in 30d, all real; memory rule hit
  Dec 1, Dec 8, Dec 14 at 768Mi, never prod. CNPG rolling updates recreate pods, so the restart rule stayed quiet
  through the resource rollout (verified).
- Runbooks + `runbook_url` annotations; Pushover `url` uses `runbook_url` when the group shares one.

## Open
- IntegrityService reports 5,400-7,700 "untracked" files per 10k checked. Either lots of orphaned files in immich's
  storage or the job is misreading paths. Not investigated.
- Hindsight also lives on this cluster and would have lost connections both nights; not checked.
