import { Chart } from "cdk8s";
import { HttpIngressPath, KubeIngress } from "cdk8s-plus-34/lib/imports/k8s";
import { Construct } from "constructs";
import { join } from "path";
import { IngressRule } from "../../imports/k8s";
import {
  VmAgent,
  VmAgentSpecResourcesLimits,
  VmAgentSpecResourcesRequests,
  VmAlert,
  VmAlertmanager,
  VmAlertmanagerConfig,
  VmAlertmanagerSpecResourcesLimits,
  VmAlertmanagerSpecResourcesRequests,
  VmSingle,
  VmSingleSpecResourcesLimits,
  VmSingleSpecResourcesRequests,
} from "../../imports/operator.victoriametrics.com";
import { GeneratedSecret } from "../../lib/secrets";
import { AddCRDs } from "../../lib/util";
import { StorageClass } from "../../lib/volume";
import { hostname, namespace } from "./app";

export class VmResources extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id);

    AddCRDs(this, join(__dirname, "crds"));

    const vmagentPort = 8429;
    new VmAgent(this, "vmagent", {
      metadata: {
        name: "metrics",
        namespace: namespace,
      },
      spec: {
        extraArgs: {
          "memory.allowedPercent": "80", // https://docs.victoriametrics.com/vmagent/#troubleshooting
          "promscrape.dropOriginalLabels": "false",
          "promscrape.streamParse": "true",
        },
        port: `${vmagentPort}`,
        remoteWrite: [
          {
            url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429/api/v1/write",
          },
        ],
        resources: {
          limits: {
            memory: VmAgentSpecResourcesLimits.fromString("768Mi"),
            cpu: VmAgentSpecResourcesLimits.fromString("1200m"),
          },
          requests: {
            memory: VmAgentSpecResourcesRequests.fromString("768Mi"),
            cpu: VmAgentSpecResourcesRequests.fromString("1200m"),
          },
        },
        scrapeInterval: "20s",
        selectAllByDefault: true,
      },
    });

    new VmAlert(this, "vmalert", {
      metadata: {
        name: "metrics",
        namespace: namespace,
      },
      spec: {
        datasource: {
          url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429",
        },
        evaluationInterval: "15s",
        extraArgs: {
          "http.pathPrefix": "/",
          "remoteWrite.disablePathAppend": "true",
          "external.url": "https://metrics.cmdcentral.xyz",
        },
        notifiers: [
          {
            url: "http://vmalertmanager-metrics.metrics.svc.cluster.local.:9093",
          },
        ],
        port: "8080",
        remoteRead: {
          url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429",
        },
        remoteWrite: {
          url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429/api/v1/write",
        },
        selectAllByDefault: true,
        ruleSelector: {
          matchLabels: {
            "alerts.cmdcentral.xyz/kind": "metrics",
          },
        },
      },
    });

    new VmAlertmanager(this, "alertmanager", {
      metadata: {
        name: "metrics",
        namespace: namespace,
      },
      spec: {
        externalUrl: "https://alertmanager.cmdcentral.xyz",
        resources: {
          requests: {
            memory: VmAlertmanagerSpecResourcesRequests.fromString("96Mi"),
          },
          limits: {
            memory: VmAlertmanagerSpecResourcesLimits.fromString("192Mi"),
          },
        },
        disableRouteContinueEnforce: true,
        // Otherwise the operator wraps every VMAlertmanagerConfig route in a
        // `namespace="<config's namespace>"` matcher, which forced lib/monitoring/alerts.ts
        // to stamp namespace=metrics over every routed alert -- so a crashlooping pod in
        // romm paged as namespace=metrics. Only one VMAlertmanagerConfig exists, so there
        // is no cross-tenant routing for the matcher to protect.
        disableNamespaceMatcher: true,
        selectAllByDefault: true, // automatically pick up all VmAlertmanagerConfigs
      },
    });
    new VmAlertmanagerConfig(this, "alertmanager-config", {
      metadata: {
        name: "default",
        namespace: namespace,
      },
      spec: {
        receivers: [
          {
            name: "email",
            emailConfigs: [
              {
                smarthost: "smtp.fastmail.com:465",
                from: "alertmanager@cmdcentral.xyz",
                to: "braxton@cmdcentral.xyz",
                hello: "alertmanager@cmdcentral.xyz",
                authUsername: "braxton@cmdcentral.xyz",
                requireTls: false,
                authPassword: {
                  key: "email_pass",
                  name: "alertmanager-secrets",
                },
              },
            ],
          },
          {
            name: "telegram",
            telegramConfigs: [
              {
                apiUrl: "https://api.telegram.org",
                chatId: 834388479,
                botToken: {
                  key: "telegram_bot_token",
                  name: "alertmanager-secrets",
                },
              },
            ],
          },
          {
            name: "pushover",
            pushoverConfigs: [
              {
                token: {
                  key: "pushover_token",
                  name: "alertmanager-secrets",
                },
                userKey: {
                  key: "pushover_user_key",
                  name: "alertmanager-secrets",
                },
                // -2 to 2
                priority: `{{if .CommonLabels.priority }}{{.CommonLabels.priority}}{{else}}0{{end}}`,
                // Tapping the notification opens the alert's runbook when it has one (see
                // runbookUrl in lib/monitoring/alerts.ts). A grouped notification whose alerts
                // disagree has no common runbook_url and keeps the stock Alertmanager link.
                url: `{{ if .CommonAnnotations.runbook_url }}{{ .CommonAnnotations.runbook_url }}{{ else }}{{ template "pushover.default.url" . }}{{ end }}`,
                urlTitle: `{{ if .CommonAnnotations.runbook_url }}Runbook{{ else }}Alertmanager{{ end }}`,
              },
            ],
          },
          {
            // Hermes investigates and reports in Telegram (apps/hermes). The
            // gateway in front of it adds the auth.
            name: "hermes",
            webhookConfigs: [
              {
                url: "http://gateway.hermes.svc.cluster.local:8090/alerts",
                sendResolved: false,
              },
            ],
          },
          {
            name: "blackhole",
          },
        ],
        route: {
          receiver: "blackhole",
          // Without this every alert shares one group, and the receiver only sees labels and
          // annotations common to the whole group: a HIGH alert firing alongside a NORMAL one
          // lost its priority (and so its quiet-hours bypass), and neither kept its runbook link.
          groupBy: ["alertname"],
          // default 4h repeat_interval is too chatty for anything that stays firing for a
          // while; once a day is plenty unless a route below overrides it
          repeatInterval: "24h",
          routes: [
            // Everything that pages also goes to Hermes. `continue` hands it on
            // to the pushover routes below.
            {
              receiver: "hermes",
              matchers: ['priority=~"0|1"'],
              continue: true,
            },
            {
              receiver: "hermes",
              matchers: ['severity="critical"', 'priority!~"0|1"'],
              continue: true,
            },
            // the weekly backup is too bandwidth-heavy to kick off manually during the day,
            // so a daily nudge just gets ignored until the next scheduled run fixes it anyway -
            // only remind roughly as often as the schedule itself runs
            {
              receiver: "pushover",
              matchers: ['alertname="VeleroBackupStaleWeekly"'],
              // nested `routes` entries are passed through untyped, so this must be the raw
              // snake_case alertmanager config key, not the camelCase `repeatInterval`. The CRD
              // schema's duration pattern doesn't accept a "d" suffix, so 7d is spelled as 168h.
              repeat_interval: "168h",
            },
            // PRIORITY.HIGH and PRIORITY.NORMAL (lib/monitoring/alerts.ts). LOW falls through
            // to the blackhole on purpose: it's the dashboard-only level.
            {
              receiver: "pushover",
              matchers: ['priority=~"0|1"'],
            },
            // victoria-metrics-k8s-stack's bundled rules carry `severity` and no `priority`.
            // Their criticals (KubeletDown, KubeAPIDown, NodeRAIDDegraded, ...) are worth a push;
            // their warnings mostly restate our own rules, so those stay on the dashboard.
            {
              receiver: "pushover",
              matchers: ['severity="critical"'],
            },
          ],
        },
        inhibitRules: [
          // Only the bundled rules use `severity`; ours have one level per alertname.
          {
            sourceMatchers: ['severity="critical"'],
            targetMatchers: ['severity="warning"'],
            equal: ["alertname"],
          },
          // One crashlooping pod used to page up to four times (external-secrets webhook,
          // 2026-11-21): CrashLooping, CrashLoopBackOffSustained, DeploymentReplicasUnavailable,
          // plus CpuThrottling re-firing on every flap. Keep the most specific alert and let the
          // others page only when it isn't covering them. Inhibition just defers: a target that
          // is still firing when its source resolves notifies then.
          //
          // Sustained exists for when CrashLooping goes quiet at saturated backoff, so it only
          // needs to page once CrashLooping stops.
          {
            sourceMatchers: ['alertname="KubernetesPodCrashLooping"'],
            targetMatchers: ['alertname="KubernetesPodCrashLoopBackOffSustained"'],
            equal: ["namespace", "pod", "container"],
          },
          // A container that keeps getting killed mid-startup naturally burns its CPU quota.
          {
            sourceMatchers: [
              'alertname=~"KubernetesPodCrashLooping|KubernetesPodCrashLoopBackOffSustained"',
            ],
            targetMatchers: ['alertname="KubernetesPodCpuThrottling"'],
            equal: ["namespace", "pod", "container"],
          },
          // These two are the outcome-based catch-alls for failures the pod rules miss. Pod
          // alerts carry no `deployment` label, so this matches on namespace alone: a second
          // broken Deployment in a namespace that is already paging waits until the first
          // one clears.
          {
            sourceMatchers: [
              'alertname=~"KubernetesPodCrashLooping|KubernetesPodCrashLoopBackOffSustained|KubernetesPodNotHealthy"',
            ],
            targetMatchers: [
              'alertname=~"KubernetesDeploymentReplicasUnavailable|KubernetesStatefulsetDown"',
            ],
            equal: ["namespace"],
          },
        ],
      },
    });

    const am_hosts = ["metrics-alerts.cmdcentral.xyz", "alertmanager.cmdcentral.xyz"];
    // KubeIngress: the backend Service is created by the VM operator, and
    // cdk8s-plus IngressBackend only accepts a Service construct.
    new KubeIngress(this, "alertmanager-ingress", {
      metadata: {
        name: "alertmanager",
        namespace: namespace,
        annotations: {
          "cert-manager.io/cluster-issuer": "letsencrypt",
        },
      },
      spec: {
        rules: am_hosts.map((h: string): IngressRule => {
          return {
            host: h,
            http: {
              paths: [
                {
                  path: "/",
                  pathType: "Prefix",
                  backend: {
                    service: {
                      name: "vmalertmanager-metrics",
                      port: {
                        name: "http",
                      },
                    },
                  },
                },
              ],
            },
          };
        }),
        tls: [
          {
            secretName: "alertmanager-tls",
            hosts: am_hosts,
          },
        ],
      },
    });

    // The UI and query/write APIs stay open: every host pushes here and the
    // CLI tooling queries metrics.cmdcentral.xyz directly. The endpoints that
    // can destroy or rewrite data take this key instead.
    const authKeys = new GeneratedSecret(this, "vmsingle-auth-keys", {
      name: "vmsingle-auth-keys",
      namespace: namespace,
      data: { ADMIN_AUTH_KEY: {} },
    });
    const authKeyFile = `file:///etc/vm/secrets/${authKeys.secretName}/ADMIN_AUTH_KEY`;

    new VmSingle(this, "vmsingle", {
      metadata: {
        name: "metrics",
        namespace: namespace,
      },
      spec: {
        replicaCount: 1, // This'll set replicas=n on deployment, so you run into PVC multi-attach errors
        retentionPeriod: "90d",
        secrets: [authKeys.secretName],
        extraArgs: Object.fromEntries(
          [
            "deleteAuthKey",
            "snapshotAuthKey",
            "forceMergeAuthKey",
            "forceFlushAuthKey",
            "search.resetCacheAuthKey",
            "metricNamesStatsResetAuthKey",
            "logNewSeriesAuthKey",
          ].map((flag) => [flag, authKeyFile]),
        ),
        storage: {
          storageClassName: StorageClass.CEPH_RBD,
          resources: {
            requests: {
              storage: VmSingleSpecResourcesRequests.fromString("120Gi"),
            },
          },
        },
        resources: {
          // Peaked at 97% of a 3Gi limit.
          limits: {
            cpu: VmSingleSpecResourcesLimits.fromString("2000m"),
            memory: VmSingleSpecResourcesLimits.fromString("5Gi"),
          },
          requests: {
            cpu: VmSingleSpecResourcesRequests.fromString("2000m"),
            memory: VmSingleSpecResourcesRequests.fromString("4Gi"),
          },
        },
      },
    });

    // KubeIngress for the same reason as alertmanager's above.
    new KubeIngress(this, "vmsingle-ingress", {
      metadata: {
        name: "metrics",
        namespace: namespace,
        annotations: {
          "cert-manager.io/cluster-issuer": "letsencrypt",
        },
      },
      spec: {
        rules: [
          {
            host: hostname,
            http: {
              paths: [
                ...["/", "/api/v1", "/api/v2"].map((path: string): HttpIngressPath => {
                  return {
                    path: path,
                    pathType: "Prefix",
                    backend: {
                      service: {
                        name: "vmsingle-metrics",
                        port: {
                          name: "http",
                        },
                      },
                    },
                  };
                }),
                {
                  path: "/vmalert",
                  pathType: "Prefix",
                  backend: {
                    service: {
                      name: "vmalert-metrics",
                      port: {
                        name: "http",
                      },
                    },
                  },
                },
                ...[
                  "/targets",
                  "/service-discovery",
                  "/config",
                  "/target-relabel-debug",
                  "/metric-relabel-debug",
                  "/target_response",
                ].map((path: string): HttpIngressPath => {
                  return {
                    path: path,
                    pathType: "Prefix",
                    backend: {
                      service: {
                        name: "vmagent-metrics",
                        port: { name: "http" },
                      },
                    },
                  };
                }),
              ],
            },
          },
        ],
        tls: [
          {
            secretName: "metrics-tls",
            hosts: [hostname],
          },
        ],
      },
    });
  }
}
