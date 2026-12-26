import { App } from "cdk8s";
import { basename } from "path";
import { NewArgoApp } from "../../lib/argo";
import { DEFAULT_APP_PROPS } from "../../lib/consts";
import { HelmApp } from "../../lib/helm";
import { OpenBaoSecret } from "../../lib/secrets";
import { infraResources } from "../../lib/util";
import { addAlerts } from "./alerts";
import { BlackboxExporter } from "./blackbox";
import { ScrapeConfigs } from "./scrapeconfigs";
import { VmResources } from "./vmresources";

export const namespace = basename(__dirname);
export const name = namespace;
// renovate: datasource=docker depName=ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack
export const version = "0.102.0";
export const hostname = "metrics.cmdcentral.xyz";

const app = new App(DEFAULT_APP_PROPS(namespace));
NewArgoApp(`${name}`, {
  namespace: namespace,
  directoryName: namespace,
});

new HelmApp(app, "stack", {
  chart: "victoria-metrics-k8s-stack",
  repo: "https://victoriametrics.github.io/helm-charts/",
  releaseName: name,
  namespace: namespace,
  version: version,
  values: {
    argocdReleaseOverride: "metrics",
    "victoria-metrics-operator": {
      resources: infraResources("20m", "192Mi", "512Mi"),
      admissionWebhooks: {
        certManager: {
          enabled: true,
          issuer: {
            kind: "ClusterIssuer",
            name: "webhook-selfsigned",
          },
        },
      },
      extraArgs: {
        "controller.disableReconcileFor":
          "PrometheusRule,ScrapeConfig,ServiceMonitor,PodMonitor,AlertmanagerConfig,Probe",
        // Defaults (15s/10s) are too tight when etcd stalls under Velero backup
        // load: the operator loses its lease and exits 1. Renewal now gets 45s
        // of retries. Must keep renew-deadline < lease-duration.
        "leader-elect-lease-duration": "60s",
        "leader-elect-renew-deadline": "45s",
      },
    },
    "kube-state-metrics": {
      resources: infraResources("10m", "160Mi", "384Mi"),
      // /livez proxies a call to the apiserver, so an apiserver stall kills KSM
      // even though KSM itself is healthy — and restarting it fixes nothing.
      // 12 x 10s tolerates 2min of apiserver unavailability before a restart.
      livenessProbe: {
        failureThreshold: 12,
      },
    },
    defaultDashboards: {
      defaultTimezone: "america/chicago",
      annotations: {
        "argocd.argoproj.io/sync-options": "ServerSideApply=true",
      },
    },
    defaultRules: {
      rules: {
        // ours is ScrapeTargetDown in alerts.ts, which leaves out the printers
        TargetDown: { enabled: false },
        // only useful with the info-level inhibit rule from kube-prometheus, which we don't have
        InfoInhibitor: { enabled: false },
      },
      groups: {
        // k3s doesn't run kube-scheduler
        // group names must match victoria-metrics-k8s-stack's default rule
        // group keys exactly (hyphenated, not camelCase) or the disable is a no-op
        "kube-scheduler.rules": {
          create: false,
        },
        // k3s doesn't run kube-scheduler
        "kubernetes-system-scheduler": {
          create: false,
        },
        // k3s doesn't run controller-manager
        "kubernetes-system-controller-manager": {
          create: false,
        },
        "kube-state-metrics": {
          create: false,
        },
        // duplicates our own KubernetesPod*/KubernetesDaemonset*/KubernetesStatefulset*
        // alerts in alerts.ts
        "kubernetes-apps": {
          create: false,
        },
        // duplicates our own KubernetesVolumeOutOfDiskSpace/KubernetesPersistentvolumeError
        "kubernetes-storage": {
          create: false,
        },
        // duplicates our own KubernetesPodCpuThrottling
        "kubernetes-resources": {
          create: false,
        },
        // Permanently firing since 2026-08-24 and 100% attributable to one benign
        // client. CNPG's instance manager readiness-probes its own Cluster every 10s
        // with a hardcoded ~500ms deadline (not .spec.probes.readiness.timeoutSeconds,
        // which is the kubelet->manager hop); ~6% of those quorum reads now miss it
        // because dropping cache=unsafe took apiserver->etcd read p99 from ~45ms to
        // ~1.3s. The client cancels, the handler finishes ~3ms late, and the apiserver
        // books it as a 500. CNPG catches this and falls back to its cached Cluster
        // definition, so nothing is degraded -- and the latency is the honest
        // sync-write floor of these disks, not something software can tune away.
        //
        // Excluding that one client leaves *zero* 5xx on the apiserver, so this group
        // measures nothing else, and our own KubernetesApiServerErrors (fires at 3% of
        // all requests; currently 0.2%) still catches a genuinely broken apiserver.
        // Only the alert group goes -- kube-apiserver-{burnrate,availability,histogram}
        // .rules stay, because the Grafana apiserver dashboards read them.
        "kube-apiserver-slos": {
          create: false,
        },
      },
      labels: {
        "alerts.cmdcentral.xyz/kind": "metrics",
      },
    },
    vmsingle: {
      enabled: false,
    },
    vmagent: {
      enabled: false,
    },
    vmalert: {
      enabled: false,
    },
    alertmanager: {
      enabled: false,
    },
    grafana: {
      enabled: false,
      ingress: {
        enabled: false,
        hosts: ["grafana.cmdcentral.xyz"], // ensures links to dashboards are correct
      },
    },
    kubeControllerManager: {
      enabled: false,
    },
    kubeScheduler: {
      enabled: false,
    },
    kubeEtcd: {
      enabled: false,
    },
    kubeApiServer: {
      vmScrape: {
        spec: {
          // Helm replaces arrays wholesale, so this restates the chart's
          // default endpoint just to add max_scrape_size.
          endpoints: [
            {
              bearerTokenFile: "/var/run/secrets/kubernetes.io/serviceaccount/token",
              port: "https",
              scheme: "https",
              tlsConfig: {
                caFile: "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
                serverName: "kubernetes",
              },
              // A long-lived apiserver accumulates a series for every
              // resource/verb/scope combination it has served, and none expire
              // until a restart. k8s-01 reached ~20MB (130k series) on
              // 2026-11-10, over vmagent's 16MiB default, and its target went
              // dark with TargetDown/KubeAPIInstanceUnreachable firing.
              max_scrape_size: "64MiB",
            },
          ],
        },
      },
    },
    kubelet: {
      vmScrape: {
        // These must sit under `spec`; set directly on vmScrape they were
        // silently ignored. Because the array replaces the chart default, its
        // three default rules are restated first.
        spec: {
          // On k3s servers the kubelet's /metrics is served by the same process
          // and registry as the embedded apiserver, so it returns the entire
          // apiserver payload: the same ~20MB that tripped the apiserver
          // target above.
          max_scrape_size: "64MiB",
          metricRelabelConfigs: [
            { action: "labeldrop", regex: "(uid)" },
            { action: "labeldrop", regex: "(id|name)" },
            {
              action: "drop",
              source_labels: ["__name__"],
              regex:
                "(rest_client_request_duration_seconds_bucket|rest_client_request_duration_seconds_sum|rest_client_request_duration_seconds_count)",
            },
            // ...and dropped here, because job="apiserver" already scrapes the
            // identical series on all three servers. On the servers this is
            // ~120k of ~130k series per scrape. Agents expose only a few dozen
            // library-level apiserver_* series, which nothing reads under
            // job="kubelet".
            {
              action: "drop",
              source_labels: ["__name__"],
              regex: "(apiserver|etcd)_.*",
            },
            { action: "labeldrop", regex: "(plan_upgrade_cattle_io.*)" },
            { action: "labeldrop", regex: "(beta_kubernetes_io.*)" },
          ],
        },
      },
    },
    "prometheus-node-exporter": {
      fullnameOverride: "node-exporter",
      tolerations: [
        {
          effect: "NoSchedule",
          operator: "Exists",
        },
        {
          key: "k3s-controlplane",
          effect: "NoExecute",
          operator: "Exists",
        },
      ],
      // The chart (>= 6.0.0) already sets filesystem mount-points-exclude and
      // fs-types-exclude; node-exporter refuses repeated flags.
      extraArgs: ["--collector.netdev.address-info"],
      resources: {
        requests: {
          cpu: "250m",
          memory: "32Mi",
        },
        limits: {
          cpu: "1",
          memory: "96Mi",
        },
      },
      vmScrape: {
        enabled: false, // we'll manually do this, too
      },
    },
  },
});

// referenced by name in vmresources.ts (alertmanager receivers)
new OpenBaoSecret(app, "alertmanager-secrets", {
  name: "alertmanager-secrets",
  namespace: namespace,
  keys: ["email_pass", "pushover_token", "telegram_bot_token"],
  refs: {
    pushover_user_key: { path: "_all/pushover-user-key", property: "value" },
  },
});

// referenced by name in scrapeconfigs.ts (hass bearer auth)
new OpenBaoSecret(app, "hass-bearer-token", {
  name: "hass-bearer-token",
  namespace: namespace,
  keys: ["token"],
});

// referenced by name in scrapeconfigs.ts (technitium bearer auth). The token
// belongs to Technitium's dashboard-view-only `metrics` user; see the ansible
// repo, roles/technitium/defaults/main.yaml, for how it was made and rotated.
new OpenBaoSecret(app, "technitium-metrics", {
  name: "technitium-metrics",
  namespace: namespace,
  keys: ["token"],
});

new BlackboxExporter(app, "blackbox");
new ScrapeConfigs(app, "scrapes");
new VmResources(app, "resources");

addAlerts(app, "alerts");

app.synth();
