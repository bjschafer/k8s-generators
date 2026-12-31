import { App, Duration, Size } from "cdk8s";
import { Cpu, EnvValue, Probe } from "cdk8s-plus-34";
import { basename } from "path";
import { AppPlus } from "../../lib/app-plus";
import { NewArgoApp } from "../../lib/argo";
import {
  DEFAULT_APP_PROPS,
  HOMELAB_CRITICAL_PRIORITY_CLASS,
  NONROOT_SECURITY_CONTEXT,
} from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { CmdcentralPodMonitor } from "../../lib/monitoring/victoriametrics";
import { OpenBaoSecret } from "../../lib/secrets";

const namespace = basename(__dirname);
const name = namespace;
const app = new App(DEFAULT_APP_PROPS(namespace));

// Metrics/health port; must listen on 0.0.0.0 for kubelet probes to reach it
const metricsPort = 2000;

NewArgoApp(name, {
  namespace: namespace,
  autoUpdate: {
    images: [
      {
        image: "cloudflare/cloudflared",
        strategy: "semver",
      },
    ],
  },
});

interface ConnectorProps {
  /** Deployment, Secret and metrics-scrape name. */
  readonly name: string;
  /** Construct id prefix. Changing it changes the Deployment's immutable selector. */
  readonly id: string;
  /** Construct id of the pod scrape. */
  readonly podMonitorId: string;
  /** Extra `cloudflared tunnel` flags, placed before `run`. */
  readonly tunnelArgs?: string[];
}

/**
 * One remotely-managed tunnel's connectors: the token Secret from OpenBao
 * (kv/kubernetes/cloudflared/<name>, field TUNNEL_TOKEN), a 2-replica
 * Deployment, and its metrics scrape. Ingress rules live in the tunnel's
 * config in the tf/cloudflare repo, not here.
 */
function connector(props: ConnectorProps) {
  const secrets = new OpenBaoSecret(app, `${props.id}-secrets`, {
    name: props.name,
    namespace: namespace,
    keys: ["TUNNEL_TOKEN"],
  });

  new AppPlus(app, `${props.id}-app`, {
    name: props.name,
    namespace: namespace,
    image: "cloudflare/cloudflared:latest",
    // --metrics 0.0.0.0:2000 makes the metrics/health endpoints reachable by the kubelet
    args: [
      "tunnel",
      "--no-autoupdate",
      "--metrics",
      `0.0.0.0:${metricsPort}`,
      ...(props.tunnelArgs ?? []),
      "run",
    ],
    resources: {
      cpu: {
        request: Cpu.millis(10),
        limit: Cpu.millis(500),
      },
      memory: {
        request: Size.mebibytes(64),
        limit: Size.mebibytes(256),
      },
    },
    replicas: 2,
    priorityClassName: HOMELAB_CRITICAL_PRIORITY_CLASS,
    ports: [{ number: metricsPort, name: "metrics" }],
    // audited safe: image ships USER=65532
    securityContext: NONROOT_SECURITY_CONTEXT,
    containerSecurityContext: NONROOT_SECURITY_CONTEXT,
    disableIngress: true,
    // No inbound traffic — Service would be unused; VmPodScrape handles metrics collection directly
    disableService: true,
    extraEnv: {
      TUNNEL_TOKEN: EnvValue.fromSecretValue({
        secret: secrets.secret,
        key: "TUNNEL_TOKEN",
      }),
    },
    livenessProbe: Probe.fromHttpGet("/ready", {
      port: metricsPort,
      initialDelaySeconds: Duration.seconds(10),
      periodSeconds: Duration.seconds(30),
      failureThreshold: 3,
    }),
    readinessProbe: Probe.fromHttpGet("/ready", {
      port: metricsPort,
      initialDelaySeconds: Duration.seconds(10),
      periodSeconds: Duration.seconds(10),
      failureThreshold: 3,
    }),
  });

  new CmdcentralPodMonitor(app, props.podMonitorId, {
    name: props.name,
    namespace: namespace,
    matchLabels: { "app.kubernetes.io/name": props.name },
    portName: "metrics",
  });
}

// The main `cmdcentral` tunnel: every published host plus WARP private-network
// routing. Stays on QUIC (the default), which WARP's UDP and ICMP need.
connector({ name: name, id: name, podMonitorId: "pm" });

// The `seafile` tunnel, serving only seafile.cmdcentral.xyz. It runs HTTP/2
// because on our Starlink downlink, edge-to-connector QUIC caps uploads at
// ~10-15 Mbit/s per request, against 60-75 Mbit/s over HTTP/2 (measured
// 2026-11-30). It has no WARP routing, so it doesn't need QUIC.
connector({
  name: `${name}-seafile`,
  id: `${name}-seafile`,
  podMonitorId: "pm-seafile",
  tunnelArgs: ["--protocol", "http2"],
});

// The `hermes` tunnel, serving only hermes.cmdcentral.net, straight to the
// Service. Hermes' NetworkPolicy lets in these pods and no other tunnel's.
connector({ name: `${name}-hermes`, id: `${name}-hermes`, podMonitorId: "pm-hermes" });

app.synth();
NewKustomize(app.outdir);
