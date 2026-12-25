import { Construct } from "constructs";
import { Alert, PRIORITY } from "../../lib/monitoring/alerts";

export function addAlerts(scope: Construct, id: string): void {
  new Alert(scope, `${id}-default`, {
    name: "logs",
    logs: true,
    rules: [
      {
        alert: "HostFilesystemReadonly",
        expr: `hostname:"k8s" AND job:"systemd-journal" AND "Remounting filesystem read-only" | stats by (hostname) count(*) logs_count | filter logs_count:>0`,
        for: "0m",
        priority: PRIORITY.NORMAL,
        annotations: {
          summary:
            "Filesystem on host {{ $labels.hostname }} was remounted read-only, probably a disk or Ceph RBD error",
        },
      },
      {
        // The vmhosts are Ivy Bridge (no AVX2), so any image rebased onto
        // EL10/UBI10 dies in the dynamic loader with this line and nothing
        // else -- from the outside it is just an unexplained crashloop
        // (cephcsi 3.18, 2026-10). The phrase stops at "x86-64" so a future
        // v4 baseline is caught too. Renamed because dotted field names are
        // not valid Prometheus label names.
        //
        // Exact-prefix on _msg, not a bare phrase: vmalert logs this rule's
        // query text verbatim when an evaluation fails (e.g. a DNS blip
        // resolving VictoriaLogs), and a phrase filter then matches that echo
        // and fires on the vmalert container. The real line is always the
        // whole message, so anchoring at the start excludes any quotation.
        alert: "ContainerCpuArchUnsupported",
        expr: `_msg:="Fatal glibc error: CPU does not support x86-64"* | stats by (kubernetes.pod_namespace, kubernetes.container_name) count(*) logs_count | filter logs_count:>0 | rename kubernetes.pod_namespace as namespace, kubernetes.container_name as container`,
        for: "0m",
        priority: PRIORITY.NORMAL,
        annotations: {
          summary:
            "{{ $labels.namespace }}/{{ $labels.container }} image requires a newer x86-64 microarch level than the hosts support -- pin the previous image",
        },
      },
    ],
  });

  // Homebox has no metrics endpoint, so its maintenance notifiers can only be
  // watched through logs. Both rules carry an explicit `_time:` filter to widen
  // vmalert's default lookback (one group interval) -- these are once-a-day
  // events, and at a 1m window a failure would be a blip that has to survive
  // Alertmanager's group_wait to reach anyone.
  new Alert(scope, `${id}-homebox`, {
    name: "homebox",
    logs: true,
    rules: [
      {
        // The phrase must start at "to" -- zerolog's console writer emits raw
        // ANSI escapes, so the line arrives as `\x1b[1mfailed to send notifiers`
        // and LogsQL tokenizes the prefix into `1mfailed`. Matching on "failed"
        // returns nothing.
        alert: "HomeboxNotifierFailed",
        expr: `_time:6h kubernetes.pod_namespace:homebox "to send notifiers" | stats count(*) logs_count | filter logs_count:>0`,
        for: "0m",
        priority: PRIORITY.NORMAL,
        annotations: {
          summary:
            "Homebox failed to deliver a maintenance notification -- check that the notifier target still accepts messages",
        },
      },
      {
        // Catches the case rule 1 cannot see: the task never ran, so nothing was
        // attempted and nothing failed. Homebox prints this line unconditionally
        // at hour 8. Window is 26h, not 24h: the hourly ticker's phase follows
        // pod start time, so a restart shifts the daily run by up to an hour and
        // a 24h window would false-fire in that gap.
        alert: "HomeboxNotifierTaskStale",
        expr: `_time:26h kubernetes.pod_namespace:homebox "run notifiers" | stats count(*) logs_count | filter logs_count:<1`,
        for: "10m",
        priority: PRIORITY.LOW,
        annotations: {
          summary: "Homebox maintenance-notifier task has not run in over a day",
        },
      },
    ],
  });

  // Bambuddy charges a print to Spoolman once, when it ends, and never retries:
  // report_usage() deletes its tracking row before it contacts Spoolman. A charge
  // that fails, or whose slot has no spool, only leaves a log line. Read against
  // backend/app/services/spoolman_tracking.py, 2026-12-25.
  //
  // Every event is logged in two formats, so the `LEVEL:logger:` prefix picks one.
  // It also keeps vmalert's echo of this query from matching (see
  // ContainerCpuArchUnsupported). `detail` is the rest of the line because each
  // message names something different: spool id, grams, or only the archive id.
  //
  // Phrases have to start on a word boundary, and "Failed to"/"failed to" differ
  // in case, hence "usage for spool". Splits under 1 g are skipped as noise.
  // Not covered: outside a tray split, a slot with no spool is only logged at DEBUG.
  new Alert(scope, `${id}-bambuddy`, {
    name: "bambuddy",
    logs: true,
    rules: [
      {
        alert: "BambuddySpoolmanUsageLost",
        expr: `_time:6h kubernetes.pod_namespace:bambuddy _msg:~"^(INFO|WARNING|ERROR):backend[.]app[.]" ("usage for spool" OR "use_spool" OR "for usage reporting" OR "for partial usage reporting" OR "Spoolman usage reporting failed" OR "Partial usage report failed" OR "Failed to store tracking data" OR "lost from split accounting" OR "has no Spoolman slot assignment") !_msg:~" 0[.][0-9]+g lost from" | extract "backend.app.<_>:<detail>" from _msg | stats by (detail) count(*) logs_count | filter logs_count:>0`,
        for: "0m",
        priority: PRIORITY.NORMAL,
        annotations: {
          summary: "Filament use missing from Spoolman: {{ $labels.detail }}",
          description:
            "Bambuddy won't retry this. If the message has no weight, get the grams from the print in https://bambuddy.cmdcentral.xyz/archives, then correct the spool in Spoolman by hand.",
        },
      },
    ],
  });

  // ledgermain (bjschafer/ledgermain #176): api.ledgermain.whizkid.dev is a
  // Workers custom domain, so it has no origin and the account's Cloudflare
  // notification policy (an *origin* error-rate alert) can never see it 5xx.
  // tf-cloudflare's `ledgermain_api_trace_events` Logpush job is the
  // replacement signal -- every invocation of that Worker lands here via the
  // same VictoriaLogs endpoint the firewall/http_requests jobs already use.
  //
  // Two conditions, because one Worker outcome doesn't cover both failure
  // modes: an uncaught throw sets Outcome to "exception", but the Worker's
  // own try/catch (src/index.ts) returns a 500 response normally, so that
  // path only ever shows up as Event.Response.Status. Confirmed against a
  // real payload (two GET /api/me and /api/nonexistent-route-check probes,
  // 2026-09-12) -- the field is capitalized `Status`, not `status`.
  new Alert(scope, `${id}-ledgermain-api`, {
    name: "ledgermain-api",
    logs: true,
    rules: [
      {
        alert: "LedgermainApiWorkerError",
        expr: `ScriptName:"ledgermain-api" AND (Outcome:"exception" OR Event.Response.Status:>=500) | stats count(*) logs_count | filter logs_count:>0`,
        for: "0m",
        priority: PRIORITY.NORMAL,
        annotations: {
          summary: "ledgermain-api threw an uncaught exception or returned a 5xx",
        },
      },
    ],
  });
}
