import { createHash } from "crypto";
import { readFileSync } from "fs";
import { join } from "path";
import { Chart, Duration, Size } from "cdk8s";
import {
  Capability,
  ConfigMap,
  ContainerRestartPolicy,
  Cpu,
  Deployment,
  DeploymentStrategy,
  DnsPolicy,
  EnvValue,
  ImagePullPolicy,
  Ingress,
  IngressBackend,
  ISecret,
  Namespaces,
  NetworkPolicy,
  NetworkPolicyIpBlock,
  NetworkPolicyPort,
  NetworkPolicyTrafficDefault,
  PersistentVolumeAccessMode,
  PersistentVolumeClaim,
  PersistentVolumeMode,
  Pods,
  Probe,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { DEFAULT_SECURITY_CONTEXT, LSIO_ENVVALUE } from "../../lib/consts";
import { NFSConcreteVolume } from "../../lib/nfs";
import { GeneratedSecret, OpenBaoSecret } from "../../lib/secrets";
import { StorageClass } from "../../lib/volume";
import { mediaLabel, namespace } from "./app";

const name = "qbittorrent";
const port = 8080;
// AirVPN's WireGuard port. gluetun is pinned to it because the NetworkPolicy
// allows nothing else out.
const wireguardPort = 1637;

export const QBITTORRENT_IMAGE = "ghcr.io/linuxserver/qbittorrent:latest";
// Upstream's `latest` is built from master; `v3` is the newest release.
export const GLUETUN_IMAGE = "ghcr.io/qdm12/gluetun:v3";

export interface QBittorrentProps {
  /** Mounted at /downloads, the same path the *arrs use, so none of them needs a remote path mapping. */
  readonly downloads: NFSConcreteVolume;
  readonly ingressSecret: ISecret;
}

function vpnHealthy(failureThreshold: number): Probe {
  return Probe.fromCommand(["/gluetun-entrypoint", "healthcheck"], {
    periodSeconds: Duration.seconds(5),
    timeoutSeconds: Duration.seconds(5),
    failureThreshold: failureThreshold,
  });
}

/**
 * qBittorrent with all of its traffic forced through AirVPN.
 *
 * Three independent things have to fail before a peer sees the home IP:
 *  1. gluetun's firewall, in the network namespace both containers share, only
 *     lets traffic out through the tunnel. The rules live in the pod's netns,
 *     so they outlast a gluetun crash.
 *  2. qBittorrent binds to tun0 (qbittorrent-config.py).
 *  3. The NetworkPolicy, enforced on the node, only lets WireGuard out.
 */
export class QBittorrent extends Chart {
  constructor(scope: Construct, id: string, props: QBittorrentProps) {
    super(scope, id);
    const labels = { "app.kubernetes.io/name": name, ...mediaLabel };

    const vpn = new OpenBaoSecret(this, "vpn", {
      name: `${name}-vpn`,
      namespace: namespace,
      keys: [
        "WIREGUARD_PRIVATE_KEY",
        "WIREGUARD_PRESHARED_KEY",
        "WIREGUARD_ADDRESSES",
        "FIREWALL_VPN_INPUT_PORTS",
      ],
    });
    const webui = new GeneratedSecret(this, "webui", {
      name: `${name}-webui`,
      namespace: namespace,
      data: { WEBUI_PASSWORD: {} },
    });

    const script = readFileSync(join(__dirname, "qbittorrent-config.py"), "utf-8");
    const config = new ConfigMap(this, "config", {
      metadata: { name: name, namespace: namespace, labels: labels },
      data: { "config.py": script },
    });
    const pvc = new PersistentVolumeClaim(this, "pvc", {
      metadata: { name: name, namespace: namespace, labels: labels },
      accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
      storage: Size.gibibytes(5),
      storageClassName: StorageClass.CEPH_RBD,
      volumeMode: PersistentVolumeMode.FILE_SYSTEM,
    });

    const configVol = Volume.fromPersistentVolumeClaim(this, "config-vol", pvc);
    const scriptVol = Volume.fromConfigMap(this, "script-vol", config);
    const downloadsVol = Volume.fromPersistentVolumeClaim(
      this,
      "downloads-vol",
      props.downloads.pvc,
    );

    const deploy = new Deployment(this, "deployment", {
      metadata: { name: name, namespace: namespace, labels: labels },
      podMetadata: {
        labels: labels,
        // The settings only apply on start, so a change has to roll the pod.
        annotations: { "checksum/config": createHash("sha256").update(script).digest("hex") },
      },
      replicas: 1,
      strategy: DeploymentStrategy.recreate(),
      securityContext: DEFAULT_SECURITY_CONTEXT,
      enableServiceLinks: false,
      // gluetun's own resolver, which goes out through the tunnel. Cluster DNS
      // would leak every tracker lookup.
      dns: { policy: DnsPolicy.NONE, nameservers: ["127.0.0.1"] },
      initContainers: [
        {
          name: "config",
          image: QBITTORRENT_IMAGE,
          imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
          command: ["python3", "/scripts/config.py"],
          envVariables: webui.toEnvValues(),
          securityContext: DEFAULT_SECURITY_CONTEXT,
          resources: {
            cpu: { request: Cpu.millis(50) },
            memory: { request: Size.mebibytes(64), limit: Size.mebibytes(128) },
          },
          volumeMounts: [
            { path: "/config", volume: configVol },
            { path: "/scripts", volume: scriptVol },
          ],
        },
        {
          name: "gluetun",
          image: GLUETUN_IMAGE,
          imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
          // Native sidecar: qBittorrent isn't started until the startup probe
          // passes, i.e. until the firewall and tunnel are both up.
          restartPolicy: ContainerRestartPolicy.ALWAYS,
          // The pod's netns outlives this container, and gluetun fails for good on
          // routing rules left by a crashed predecessor. Clearing them can't leak:
          // the firewall's DROP policy is still in place.
          // https://github.com/qdm12/gluetun-wiki/blob/main/setup/advanced/kubernetes.md
          command: [
            "/bin/sh",
            "-c",
            [
              "while ip rule del table 51820 2>/dev/null; do :; done",
              "while ip -6 rule del table 51820 2>/dev/null; do :; done",
              "exec /gluetun-entrypoint",
            ].join("\n"),
          ],
          envVariables: {
            ...vpn.toEnvValues(),
            VPN_SERVICE_PROVIDER: EnvValue.fromValue("airvpn"),
            VPN_TYPE: EnvValue.fromValue("wireguard"),
            WIREGUARD_ENDPOINT_PORT: EnvValue.fromValue(String(wireguardPort)),
            SERVER_COUNTRIES: EnvValue.fromValue("United States"),
            // The web UI, reached over the pod network rather than the tunnel.
            FIREWALL_INPUT_PORTS: EnvValue.fromValue(String(port)),
            TZ: LSIO_ENVVALUE.TZ,
          },
          securityContext: {
            ...DEFAULT_SECURITY_CONTEXT,
            capabilities: { add: [Capability.NET_ADMIN] },
          },
          resources: {
            cpu: { request: Cpu.millis(50) },
            memory: { request: Size.mebibytes(64), limit: Size.mebibytes(256) },
          },
          startup: vpnHealthy(60),
          // Takes the web UI out of service while the VPN is down, which is what
          // makes ArrDownloadClientUnavailable cover the tunnel too. No liveness
          // probe: gluetun reconnects by itself.
          readiness: vpnHealthy(3),
        },
      ],
      containers: [
        {
          name: name,
          image: QBITTORRENT_IMAGE,
          imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
          ports: [{ name: "http", number: port }],
          envVariables: {
            ...LSIO_ENVVALUE,
            WEBUI_PORT: EnvValue.fromValue(String(port)),
            // AirVPN forwards the reserved port to the same port on our side.
            TORRENTING_PORT: vpn.toEnvValues().FIREWALL_VPN_INPUT_PORTS,
          },
          securityContext: DEFAULT_SECURITY_CONTEXT,
          resources: {
            cpu: { request: Cpu.millis(250) },
            memory: { request: Size.mebibytes(512), limit: Size.gibibytes(2) },
          },
          readiness: Probe.fromTcpSocket({ port: port }),
          liveness: Probe.fromTcpSocket({
            port: port,
            initialDelaySeconds: Duration.minutes(1),
          }),
          volumeMounts: [
            { path: "/config", volume: configVol },
            { path: "/downloads", volume: downloadsVol },
          ],
        },
      ],
    });

    new NetworkPolicy(this, "netpol", {
      metadata: { name: name, namespace: namespace, labels: labels },
      selector: deploy,
      ingress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          {
            peer: Pods.select(this, "media-pods", {
              namespaces: Namespaces.select(this, "media-ns", {
                labels: { "kubernetes.io/metadata.name": namespace },
              }),
            }),
            ports: [NetworkPolicyPort.tcp(port)],
          },
          {
            // Book requests are sent here as a download client.
            peer: Pods.select(this, "bookorbit-pods", {
              namespaces: Namespaces.select(this, "bookorbit-ns", {
                labels: { "kubernetes.io/metadata.name": "bookorbit" },
              }),
              labels: { "app.kubernetes.io/name": "bookorbit" },
            }),
            ports: [NetworkPolicyPort.tcp(port)],
          },
          {
            peer: Pods.select(this, "traefik-pods", {
              namespaces: Namespaces.select(this, "traefik-ns", {
                labels: { "kubernetes.io/metadata.name": "kube-system" },
              }),
              labels: { "app.kubernetes.io/name": "traefik" },
            }),
            ports: [NetworkPolicyPort.tcp(port)],
          },
        ],
      },
      egress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          {
            peer: NetworkPolicyIpBlock.ipv4(this, "internet", "0.0.0.0/0", [
              "10.0.0.0/8",
              "172.16.0.0/12",
              "192.168.0.0/16",
            ]),
            ports: [NetworkPolicyPort.udp(wireguardPort)],
          },
        ],
      },
    });

    const svc = deploy.exposeViaService({
      name: name,
      ports: [{ name: "http", port: port, targetPort: port }],
    });

    const ingress = new Ingress(this, "ingress", {
      metadata: { name: name, namespace: namespace, labels: labels },
    });
    const host = `${name}.cmdcentral.xyz`;
    ingress.addHostRule(host, "/", IngressBackend.fromService(svc, { port: port }));
    ingress.addTls([{ hosts: [host], secret: props.ingressSecret }]);
  }
}
