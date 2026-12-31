import { App, Chart } from "cdk8s";
import { Protocol, Service, ServiceType } from "cdk8s-plus-34";
import { basename } from "path";
import { CLUSTER_ISSUER, DEFAULT_APP_PROPS, externalDnsHostname } from "../../lib/consts";
import { CachedHelm } from "../../lib/helm";
import { ArgoAppSource, NewArgoApp } from "../../lib/argo";
import { Construct } from "constructs";
import { StorageClass } from "../../lib/volume";
import { VmAlert, VmPodScrape, VmServiceScrape } from "../../imports/operator.victoriametrics.com";
import { LOGS_RULE } from "../../lib/monitoring/alerts";
import { GeneratedSecret } from "../../lib/secrets";
import { addAlerts } from "./alerts";

export const namespace = basename(__dirname);
const name = namespace;
const app = new App(DEFAULT_APP_PROPS(namespace));
// renovate: datasource=helm depName=victoria-logs-single registryUrl=https://victoriametrics.github.io/helm-charts/
const version = "0.13.16";

NewArgoApp(name, {
  sync_policy: {
    automated: {
      prune: true,
      selfHeal: true,
    },
  },
  namespace: namespace,
  source: ArgoAppSource.GENERATORS,
  recurse: true,
});

class VMLogs extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id);
    const hostname = "http://prod-victoria-logs-single-server.logs.svc.cluster.local:9428";

    // Query and insert stay open; deleting logs and the other admin endpoints
    // take this key. delete.enable is on, so without it anyone on the LAN
    // could wipe logs.
    const authKeys = new GeneratedSecret(this, "vlogs-auth-keys", {
      name: "vlogs-auth-keys",
      namespace: namespace,
      data: { ADMIN_AUTH_KEY: {} },
    });
    const authKeyDir = "/etc/vlogs-auth";
    const authKeyFile = `file://${authKeyDir}/ADMIN_AUTH_KEY`;

    new CachedHelm(this, "vmlogs", {
      chart: "victoria-logs-single",
      repo: "https://victoriametrics.github.io/helm-charts/",
      version: version,
      releaseName: "prod",
      namespace: namespace,
      values: {
        server: {
          extraArgs: {
            maxConcurrentInserts: "32",
            "syslog.listenAddr.tcp": ":1514",
            "syslog.listenAddr.udp": ":1514",
            "syslog.timezone": "America/Chicago",
            "memory.allowedPercent": "80", // https://docs.victoriametrics.com/vmagent/#troubleshooting
            "delete.enable": "true",
            ...Object.fromEntries(
              [
                "deleteAuthKey",
                "forceMergeAuthKey",
                "forceFlushAuthKey",
                "partitionManageAuthKey",
                "logNewStreamsAuthKey",
              ].map((flag) => [flag, authKeyFile]),
            ),
          },
          extraVolumes: [{ name: "auth-keys", secret: { secretName: authKeys.secretName } }],
          extraVolumeMounts: [{ name: "auth-keys", mountPath: authKeyDir, readOnly: true }],
          retentionPeriod: "3", // months
          retentionDiskSpaceUsage: "75GiB",
          podSecurityContext: {
            // avoid a slow recursive chown of the volume on every restart
            // on Ceph RBD over spinning disks
            fsGroupChangePolicy: "OnRootMismatch",
          },
          persistentVolume: {
            enabled: true,
            storageClassName: StorageClass.CEPH_RBD,
            size: "80Gi",
          },
          resources: {
            limits: {
              cpu: "2000m",
              memory: "3Gi",
            },
            requests: {
              cpu: "400m",
              memory: "3Gi",
            },
          },
          ingress: {
            enabled: true,
            annotations: {
              "cert-manager.io/cluster-issuer": CLUSTER_ISSUER.name,
            },
            hosts: [
              {
                name: "logs.cmdcentral.xyz",
                path: ["/"],
                port: "http",
              },
            ],
            tls: [
              {
                secretName: "logs-ingress-tls",
                hosts: ["logs.cmdcentral.xyz"],
              },
            ],
          },
        },

        vector: {
          enabled: true,
          resources: {
            limits: {
              cpu: "400m",
              memory: "1Gi",
            },
            requests: {
              cpu: "250m",
              memory: "128Mi",
            },
          },
          customConfig: {
            // Deep-merged over the chart's default vector config. We override
            // the `parser` remap to promote a JSON app-log level to a top-level
            // `level` field so `level:error` / `level:warn*` work cluster-wide,
            // matching the host-side vector (ansible roles/vector).
            transforms: {
              parser: {
                source: [
                  ".log = parse_json(.message) ?? .message",
                  "del(.message)",
                  "if is_object(.log) {",
                  // CNPG wraps every postgres and pgbouncer line as
                  // {"level":"info","msg":"record","record":{...}}, so VL-Msg-Field picked up
                  // the literal word "record" as _msg and word searches over the postgres
                  // namespace matched nothing. Promote the inner message (postgres: `message`,
                  // pgbouncer: `msg`) and severity; the full record stays under log.record.
                  '  if .log.msg == "record" && is_object(.log.record) {',
                  "    inner = .log.record.message || .log.record.msg",
                  "    if inner != null {",
                  "      .log.msg = inner",
                  "    }",
                  "    sev = .log.record.error_severity || .log.record.level",
                  "    if sev != null {",
                  "      .log.level = sev",
                  "    }",
                  "  }",
                  "  lvl = .log.level || .log.severity || .log.lvl || .log.loglevel || .log.levelname",
                  "  if lvl != null {",
                  '    .level = downcase(to_string(lvl) ?? "")',
                  // postgres' routine severity is LOG; keep `level:info` meaning routine
                  '    if .level == "log" {',
                  '      .level = "info"',
                  "    }",
                  "  }",
                  "}",
                ].join("\n"),
              },
            },
            sinks: {
              vlogs: {
                endpoints: [`${hostname}/insert/elasticsearch`],
              },
            },
          },
          tolerations: [
            {
              effect: "NoSchedule",
              key: "node-role.kubernetes.io/master",
              operator: "Exists",
            },
            {
              effect: "NoSchedule",
              key: "node-role.kubernetes.io/control-plane",
              operator: "Exists",
            },
            {
              effect: "NoExecute",
              key: "k3s-controlplane",
              operator: "Exists",
            },
            {
              effect: "NoExecute",
              key: "node.kubernetes.io/not-ready",
              operator: "Exists",
            },
            {
              effect: "NoExecute",
              key: "node.kubernetes.io/unreachable",
              operator: "Exists",
            },
            {
              effect: "NoSchedule",
              key: "node.kubernetes.io/disk-pressure",
              operator: "Exists",
            },
            {
              effect: "NoSchedule",
              key: "node.kubernetes.io/memory-pressure",
              operator: "Exists",
            },
            {
              effect: "NoSchedule",
              key: "node.kubernetes.io/pid-pressure",
              operator: "Exists",
            },
            {
              effect: "NoSchedule",
              key: "node.kubernetes.io/unschedulable",
              operator: "Exists",
            },
          ],
        },
      },
    });

    const syslog = new Service(this, "syslog", {
      metadata: {
        name: "syslog",
        namespace: namespace,
        annotations: {
          ...externalDnsHostname("syslog.cmdcentral.xyz"),
        },
      },
      type: ServiceType.LOAD_BALANCER,
      ports: [
        { name: "tcp", port: 514, targetPort: 1514, protocol: Protocol.TCP },
        { name: "udp", port: 514, targetPort: 1514, protocol: Protocol.UDP },
      ],
    });
    // The pods belong to the victoria-logs chart, so select them by label.
    syslog.selectLabel("app", "server");
    syslog.selectLabel("app.kubernetes.io/instance", "prod");
    syslog.selectLabel("app.kubernetes.io/name", "victoria-logs-single");

    new VmServiceScrape(this, "servicescrape", {
      metadata: {
        name: name,
        namespace: namespace,
      },
      spec: {
        selector: {
          matchLabels: {
            "app.kubernetes.io/component": "server",
            "app.kubernetes.io/name": "victoria-logs-single",
          },
        },
        endpoints: [
          {
            port: "http",
          },
        ],
      },
    });

    new VmPodScrape(this, "vector-podmonitor", {
      metadata: {
        name: name,
        namespace: namespace,
      },
      spec: {
        selector: {
          matchLabels: {
            "app.kubernetes.io/name": "vector",
            "app.kubernetes.io/instance": "prod",
          },
        },
        podMetricsEndpoints: [{ port: "prom-exporter" }],
      },
    });

    new VmAlert(this, "alert", {
      metadata: {
        name: name,
        namespace: namespace,
      },
      spec: {
        datasource: {
          url: hostname,
        },
        notifiers: [
          {
            url: "http://vmalertmanager-metrics.metrics.svc.cluster.local.:9093",
          },
        ],
        remoteRead: {
          url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429",
        },
        remoteWrite: {
          url: "http://vmsingle-metrics.metrics.svc.cluster.local.:8429",
        },
        ruleSelector: {
          matchLabels: LOGS_RULE,
        },
        extraArgs: { "rule.defaultRuleType": "vlogs" },
      },
    });
  }
}

addAlerts(app, "alerts");

new VMLogs(app, "vm-logs");
app.synth();
