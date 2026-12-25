# kured reboots -> 80-95s database outages, crashloop alert flood (2026-12-25)

Times CST. Related: `20261217-immich-cnpg-failover.md` (different cause, same alert).

## Symptom
- Reported as "postgres container in immich-1 died in place" plus a pile of crashloop pages, and a surprising
  netbox-worker page at 06:55.
- ~9 Pushover sends, 06:55-07:56, counting resolves.

## Root cause
- New kernel; kured drained and rebooted all four workers: work-01 06:31, work-02 06:41, work-04 07:08, work-03 07:36.
- Each drain of a node holding a primary makes CNPG switch over. Normal cost ~15s (06:31: 12:30:58 -> 12:31:10 UTC).
  Two were slow because the same drain evicted a single-replica CNPG component:
  - 07:08: the operator. immich-2 promoted within ~8s, but `immich-rw` only moves when the operator sets the primary
    label. New operator pod acquired the lease 13:09:44 UTC, label set 13:09:53. ~90s.
  - 07:36: the `barman-cloud` plugin. Operator alive on work-02 but looping on `Error loading plugins, retrying`; it
    won't reconcile a Cluster whose plugin is unreachable (upstream cloudnative-pg#11655, open). Plugin back 13:37:27,
    immich and prod labels 13:37:41 / 13:37:57. Prod and immich primaries were both on work-03.
- immich-1's restart was the demotion: fast shutdown, `Old primary shutdown complete`, exit 0, restart as replica.
- netbox-worker was not Postgres. netbox-valkey was evicted from work-02 at 06:41:44 and up on work-01 at 06:48:06. No
  PVC, so no volume reattach: `totalImagesPullingTime=5m35s`. 40-odd pods pulled images on work-01 at once, disk >90%
  busy. k3s defaults to `serializeImagePulls: false` with no `maxParallelImagePulls`.

## Fixes
- `apps/cnpg`: 2 replicas each of operator and barman-cloud, required anti-affinity. barman-cloud only supports >1
  since v0.16.0 (plugin-barman-cloud#1105); before that the non-leader never went Ready. Both are `homelab-critical`:
  required anti-affinity leaves prod few eligible nodes, and rolling it out preempted an operator pod on work-04.
- `apps/postgres`: prod `podAntiAffinityType: required`. All three instances had ended up on work-02. immich left on
  the default.
- Measured after: the prod rollout's switchover had ~10s without a primary (22:16:37 -> 22:16:47 UTC), one app restart.
- `CNPGInstanceRestarted` ignores exit 0; `KubernetesPodCrashLooping` needs unreadiness in the last 3m. Backtests are in
  the rule comments.
- ansible repo, `k3s_agent`: kubelet drop-in with `maxParallelImagePulls: 5`.

## Rejected
- Reboot window for kured: user is fine with daytime reboots.
- Readiness window of 5m in the crashloop rule: still fired for bookorbit and pfwiki, which had recovered.

## Red herrings
- `Cannot extract Pod status` in the operator log is all over this and harmless here: instance pods restarting. In the
  12-17 incident the same line meant a starved instance manager.
- Restart jumps in Prometheus at 07:39 (`bookorbit 5->9`) are kube-state-metrics being away 07:36-07:39, not a burst.
