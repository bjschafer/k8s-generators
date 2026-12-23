---
name: grafana-dashboards
description: How Grafana dashboards are managed — GitOps via ConfigMaps, gcx as the sync tool, and the path toward Foundation SDK
metadata:
  type: project
---

# Grafana Dashboard Management

## Current Architecture

Dashboards are stored as JSON in `resources/Dashboard/*.json` and injected into Grafana via Kubernetes ConfigMaps with the `grafana_dashboard: "1"` label. The Grafana Helm chart runs a k8s-sidecar container that watches for these ConfigMaps and loads them into Grafana's provisioning directory automatically.

`apps/grafana/app.ts` → `loadDashboards()` reads every `.json` from `resources/Dashboard/`, extracts the inner `spec` from the gcx wrapper format, and emits one `grafana-dashboard-<uid>` ConfigMap per file. Adding a new dashboard is: drop a JSON in `resources/Dashboard/`, run `mise run build`, commit, push.

## The gcx Wrapper Format

`gcx resources pull` saves dashboards in a Kubernetes-style API object (gcx
replaced the deprecated `grafanactl` in 2026-09; the format is unchanged and
still pulls as `v0alpha1` against Grafana 13.2):
```json
{
  "apiVersion": "dashboard.grafana.app/v0alpha1",
  "kind": "Dashboard",
  "metadata": { "name": "<uid>", ... },
  "spec": { /* actual Grafana dashboard JSON */ }
}
```

The ConfigMap data needs just the `spec` content — that's what Grafana provisioning understands. `loadDashboards()` does `raw.spec ?? raw` so plain dashboard JSON (no wrapper) also works.

## Editing Workflow

`allowUiUpdates: true` is intentionally kept. Grafana allows UI edits but the sidecar resyncs from git on each GitOps cycle, which means:
- UI edits are ephemeral unless explicitly saved back to git
- **Save workflow**: edit in Grafana UI → `gcx resources pull dashboards/<uid> -p <scratch> --include-managed` → copy the pulled file over `resources/Dashboard/<Folder>/<file>.json`, stripping every annotation except `grafana.app/folder` → `mise run build` → commit

Two gcx details matter here:
- **Pull to a scratch dir, never `./resources`.** gcx writes to
  `<kind>.<version>.<group>/<uid>.json` (e.g.
  `dashboards.v0alpha1.dashboard.grafana.app/`), not grafanactl's `Dashboard/`.
  Pulled into `./resources`, that directory would sit outside
  `resources/Dashboard/` and be ignored.
- **`--include-managed`.** Sidecar-provisioned dashboards are annotated
  `grafana.app/managedBy: classic-file-provisioning`; without the flag pull
  writes nothing and still exits 0.
- **Strip the provisioning annotations.** Pulls add `managedBy`, `managerId`,
  `sourcePath`, `sourceChecksum`, `sourceTimestamp`; the last two change on
  every sync. Verified 2026-09-12 on `HMU4As47z`: with those removed, the pull
  is semantically identical to the committed file.

Agents: see the `gcx` skill (`.claude/skills/gcx/`).

## Folder Support

Wired up and in use. `loadDashboardsFromDir()` recurses through
`resources/Dashboard/`, and the folder is the subdirectory path relative to that
root. The sidecar reads it off the `k8s-sidecar-target-directory` annotation --
*not* `grafana_folder`, which is what the chart's docs suggest and what this
section used to claim.

- `resources/Dashboard/<Folder>/<name>.json` -> Grafana folder `<Folder>`
- Root-level files, and the `General/` subdirectory, emit no annotation and land
  in Grafana's "General". That is the convention for "no folder".
- Nested subdirectories produce a slash-joined name; nothing currently uses this.

### Dashboard identity is the uid, not the filename

The uid resolves as `spec.uid ?? metadata.name ?? basename(file)`. In practice
every dashboard pulled with grafanactl/gcx carries `metadata.name`, so **the filename
does not determine identity**. Consequences worth knowing before reorganising:

- Renaming or moving a JSON file keeps the uid, so Grafana *upserts* the existing
  dashboard -- new title, new folder, same dashboard, history intact. It does not
  create a duplicate. This is how `Non-Tech/printers.json` became
  `Printers/klipper.json`.
- The ConfigMap name derives from the uid too (`grafana-dashboard-<uid>`), so a
  move leaves no orphaned ConfigMap for Argo to prune.
- Conversely, *changing* `metadata.name` forks a new dashboard and abandons the
  old one. Don't, unless that is the intent.

## v2 schema dashboards are inert

`loadDashboardsFromDir()` skips any file whose `apiVersion` matches `/v2` (added
in 0b41ed8f). The sidecar's file provisioner only understands the v1 `panels`
array; v2 replaced it with `elements`/`layout`, and feeding that through produces
a broken ConfigMap rather than a failure you'd notice.

Currently inert, present in `resources/` as source but deployed by nobody:

- `Printers/filament.json` (v2beta1)

`General/home-new.json` (v2alpha1) used to be listed here too. The file was deleted
in 2026-12; its UI-managed copy (`br4gjs2`) stays until someone deletes it in Grafana.

These live in Grafana as UI-managed dashboards. **GitOps does not own them**, so
editing or moving the file changes nothing -- including moving it between folder
directories, since no ConfigMap is emitted to carry the folder annotation. Move
them in the UI instead.

There is no cheap way back to v1. `gcx resources pull
dashboards.v1.dashboard.grafana.app/<uid>` is accepted, but Grafana returns
`v2beta1` with `elements` regardless -- a dashboard stored as v2 is not
down-converted on read. Recovering one means rebuilding it against the v1 schema
by hand, or waiting for the sidecar to learn v2.

## House conventions (2026-12 pass)

Every v1 dashboard follows these. Keep new ones consistent, and re-apply them when
importing an upstream dashboard:

- **Datasource**: one hidden variable named `datasource`, query
  `victoriametrics-metrics-datasource`, and every metrics panel, target and variable
  uses `{"type": "victoriametrics-metrics-datasource", "uid": "${datasource}"}`. Upstream
  dashboards ship a variable of type `prometheus`; there is no datasource of that type
  here, so it resolves to nothing and the whole dashboard errors.
- **Variables with one possible value are hidden** (`hide: 2`), e.g. `cluster`.
- **Time**: `timezone: browser`, shared crosshair (`graphTooltip: 1`), refresh no faster
  than 30s. Exception: the Alliant board is pinned to `America/Chicago`, because its
  daily buckets are billing days.
- **Navigation**: the first tag is the folder's tag (`ceph`, `kubernetes`, `network`,
  `hosts`, ...), and the first link is a dropdown over that tag. Home has one dropdown
  per tag, so a dashboard without its folder tag can't be reached from Home.
- **Every dashboard has a `description`** saying what question it answers.
- **No Angular panels** (`graph`, `singlestat`, `table-old`, `grafana-piechart-panel`).
  Grafana 13 refuses to load the plugins.
- **Graphs that are empty when all is well** (`... > 0`) set `noValue`, so they don't read
  as broken.

Label traps when adapting upstream queries:

| Upstream expects | Here it is |
|---|---|
| `job="cadvisor"` | `job="kubelet", metrics_path="/metrics/cadvisor"` |
| `job="kube-apiserver"` | `job="apiserver"` |
| `job="coredns"` | `job="core-dns"` |
| `kube_pod_labels`, `kube_node_labels` | not exported by kube-state-metrics |
| `cnpg_pg_stat_bgwriter_checkpoint*` | `cnpg_pg_stat_checkpointer_*` (Postgres 17+) |
| `1 - rate(node_cpu_seconds_total{mode="idle"})` | goes negative on the k8s VMs, which over-report idle; sum the busy modes instead |
| `pve_cpu_usage_ratio / pve_cpu_usage_limit` | `pve_cpu_usage_ratio` alone; it's already a 0-1 share |

## Checking dashboards before pushing

A query audit alone misses bad datasource wiring, plugin refusals and layout problems, so
render them. Run a throwaway Grafana of the deployed version with podman
(`--network host`, bound to `127.0.0.1`, anonymous admin), and provision:

- datasources with the production uids: `fe6cssq0m2v40d` -> `https://metrics.cmdcentral.xyz`,
  `fe9j59s06pc74c` -> `https://logs.cmdcentral.xyz` (neither needs auth on the LAN)
- the unwrapped `spec` of each file, in the same folder layout

Then open `/d/<uid>?kiosk` with a viewport taller than the dashboard, because panels load
lazily. Not covered there: the Alliant board (Postgres datasource) and starred lists
(need a user).

## Dashboard Size

ConfigMaps have a 1 MB limit per object. Current dashboards (authentik: 38 KB, ceph-perf-drilldown: 28 KB) are well under. Only a concern for very large dashboards with many panels.

## Future: Grafana Foundation SDK

The [Grafana Foundation SDK](https://github.com/grafana/grafana-foundation-sdk) is a TypeScript library for building dashboards as type-safe code. Instead of editing raw JSON, you'd define dashboards in `apps/grafana/dashboards/*.ts`, call `.build()` to get the JSON spec, and feed that into the same ConfigMap pattern.

Benefits: type checking on panel config, IDE completion, PromQL expressions as strings caught at compile time if wrapped, diffs are code not JSON blobs.

**Risk to check before adopting**: Foundation SDK schema versions track Grafana minor versions. Before adding it, verify the SDK release matches the deployed Grafana version (`grafana/app.ts` has the Helm chart version). The SDK ships per-Grafana-version packages — wrong version means schema mismatches or missing panel types.

**Migration path**: one dashboard as a proof-of-concept TypeScript file. The build output slots right into the existing `loadDashboards()` pattern — no other infra change needed.

## What NOT to use gcx for

`gcx resources push` (and `edit`, `dashboards create/update`, `dev serve`, which
all write to Grafana) is not the deployment path — GitOps handles that. Use gcx only for:
1. Pulling the current live state of a dashboard back to `resources/Dashboard/` (to capture UI edits)
2. Inspecting/listing dashboards by UID
3. Validating dashboard JSON against the live instance before committing
