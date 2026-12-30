import { readFileSync } from "fs";
import { join } from "path";
import { Chart, Size } from "cdk8s";
import {
  ConfigMap,
  Cpu,
  DeploymentStrategy,
  EnvValue,
  FsGroupChangePolicy,
  ImagePullPolicy,
  NetworkPolicy,
  NetworkPolicyIpBlock,
  NetworkPolicyPort,
  NetworkPolicyTrafficDefault,
  Namespaces,
  PersistentVolumeAccessMode,
  PersistentVolumeClaim,
  Pods,
  Probe,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { AppPlus } from "../../lib/app-plus";
import {
  BACKUP_ANNOTATION_EXCLUDE,
  NONROOT_SECURITY_CONTEXT_UID,
  RELOADER_ENABLED,
  TZ,
} from "../../lib/consts";
import { OpenBaoSecret } from "../../lib/secrets";
import { StorageClass } from "../../lib/volume";

// renovate: datasource=docker depName=docker.io/library/node
const nodeVersion = "24-bookworm-slim";
// renovate: datasource=docker depName=docker.io/library/python
const pythonVersion = "3.15-alpine";

const name = "obsidian";
const port = 8080;

export interface ObsidianProps {
  readonly namespace: string;
  // The only workload allowed to call the vault API.
  readonly gateway: AppPlus;
}

/**
 * One Obsidian vault kept current by the official headless sync client, with a
 * small HTTP API over the folders listed in OpenBao (obsidian/server.py).
 *
 * The client holds the account login and vault key, so it gets its own pod and
 * volume, and the API container beside it mounts neither.
 *
 * Deploys idle. To set it up, once:
 *
 *   kubectl -n hermes exec -it deploy/obsidian -c sync -- ob login
 *   kubectl -n hermes exec -it deploy/obsidian -c sync -- \
 *     ob sync-setup --vault "<vault>" --path /data/vault --device-name hermes
 *   # optional: folders never to download at all
 *   kubectl -n hermes exec -it deploy/obsidian -c sync -- \
 *     ob sync-config --path /data/vault --excluded-folders "<a>,<b>"
 *   kubectl -n hermes exec deploy/obsidian -c sync -- touch /data/state/enabled
 *
 * The readable folders are the comma-separated FOLDERS field of
 * kv/kubernetes/hermes/obsidian. Errors from the client are in the pod log, the
 * rest in /data/state/obsidian-headless/sync/<id>/sync.log.
 */
export class Obsidian extends Chart {
  constructor(scope: Construct, id: string, props: ObsidianProps) {
    super(scope, id, { namespace: props.namespace });

    const folders = new OpenBaoSecret(this, "folders", {
      name: name,
      namespace: props.namespace,
      keys: ["FOLDERS"],
    });

    const code = Volume.fromConfigMap(
      this,
      "code-vol",
      new ConfigMap(this, "code", {
        metadata: { name: "obsidian-code", namespace: props.namespace },
        data: Object.fromEntries(
          ["package.json", "package-lock.json", "server.py", "sync.sh"].map((file) => [
            file,
            readFileSync(join(__dirname, "obsidian", file), "utf-8"),
          ]),
        ),
      }),
    );

    // Holds the login, so it stays out of backups. Everything else on it syncs
    // back down; losing it means running the setup again.
    const data = Volume.fromPersistentVolumeClaim(
      this,
      "data-vol",
      new PersistentVolumeClaim(this, "data", {
        metadata: {
          name: "obsidian-data",
          namespace: props.namespace,
          labels: { [BACKUP_ANNOTATION_EXCLUDE]: "true" },
        },
        accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
        storage: Size.gibibytes(10),
        storageClassName: StorageClass.CEPH_RBD,
      }),
    );
    const modules = Volume.fromEmptyDir(this, "modules-vol", "modules");
    const tmp = Volume.fromEmptyDir(this, "tmp-vol", "tmp");

    const securityContext = {
      ...NONROOT_SECURITY_CONTEXT_UID(1000, 1000),
      readOnlyRootFilesystem: true,
    };
    const podSecurityContext = {
      ...securityContext,
      fsGroup: 1000,
      fsGroupChangePolicy: FsGroupChangePolicy.ON_ROOT_MISMATCH,
    };
    const nodeImage = `docker.io/library/node:${nodeVersion}`;

    const api = new AppPlus(this, "app", {
      name: name,
      namespace: props.namespace,
      image: `docker.io/library/python:${pythonVersion}`,
      annotations: RELOADER_ENABLED,
      command: ["python3", "-B", "/code/server.py"],
      ports: [port],
      resources: {
        cpu: { request: Cpu.millis(10), limit: Cpu.units(1) },
        memory: { request: Size.mebibytes(32), limit: Size.mebibytes(256) },
      },
      securityContext: podSecurityContext,
      containerSecurityContext: securityContext,
      automountServiceAccount: false,
      enableServiceLinks: false,
      extraEnv: { TZ: EnvValue.fromValue(TZ) },
      // Healthy before setup, so an unconfigured client doesn't hold up a sync.
      readinessProbe: Probe.fromHttpGet("/healthz", { port: port }),
      livenessProbe: Probe.fromHttpGet("/healthz", { port: port }),
      deploymentStrategy: DeploymentStrategy.recreate(),
      disableIngress: true,
    });

    const [server] = api.Deployment.containers;
    server.mount("/code", code, { readOnly: true });
    server.mount("/vault", data, { subPath: "vault", readOnly: true });
    server.mount("/vault/Hermes Inbox", data, { subPath: "vault/Hermes Inbox" });
    server.mount("/status", data, { subPath: "status", readOnly: true });
    server.mount(
      "/folders",
      Volume.fromSecret(this, "folders-vol", folders.secret, { optional: true }),
      { readOnly: true },
    );

    // Installs the client from the lockfile. Its own container, without the data
    // volume, so no package's install script can see the login.
    api.Deployment.addInitContainer({
      name: "install",
      image: nodeImage,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      command: [
        "sh",
        "-ec",
        "cp /code/package.json /code/package-lock.json /opt/ob/ && cd /opt/ob && npm ci --omit=dev --no-audit --no-fund",
      ],
      envVariables: { HOME: EnvValue.fromValue("/tmp") },
      securityContext: securityContext,
      volumeMounts: [
        { path: "/code", volume: code, readOnly: true },
        { path: "/opt/ob", volume: modules },
        { path: "/tmp", volume: tmp },
      ],
      resources: {
        cpu: { request: Cpu.millis(10) },
        memory: { request: Size.mebibytes(64), limit: Size.mebibytes(512) },
      },
    });
    // The subPaths above have to exist, owned by us, before the containers start.
    api.Deployment.addInitContainer({
      name: "layout",
      image: nodeImage,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      command: [
        "sh",
        "-ec",
        'mkdir -p /data/state /data/status "/data/vault/Hermes Inbox"; chmod 700 /data/state',
      ],
      securityContext: securityContext,
      volumeMounts: [{ path: "/data", volume: data }],
      resources: {
        cpu: { request: Cpu.millis(10) },
        memory: { request: Size.mebibytes(16), limit: Size.mebibytes(128) },
      },
    });

    api.Deployment.addContainer({
      name: "sync",
      image: nodeImage,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      command: ["sh", "/code/sync.sh"],
      envVariables: {
        TZ: EnvValue.fromValue(TZ),
        HOME: EnvValue.fromValue("/data/state"),
        XDG_CONFIG_HOME: EnvValue.fromValue("/data/state"),
        PATH: EnvValue.fromValue("/opt/ob/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"),
      },
      securityContext: securityContext,
      volumeMounts: [
        { path: "/code", volume: code, readOnly: true },
        { path: "/opt/ob", volume: modules, readOnly: true },
        { path: "/data", volume: data },
        { path: "/tmp", volume: tmp },
      ],
      resources: {
        cpu: { request: Cpu.millis(20), limit: Cpu.units(1) },
        memory: { request: Size.mebibytes(128), limit: Size.gibibytes(1) },
      },
    });

    new NetworkPolicy(this, "network-policy", {
      metadata: { name: name, namespace: props.namespace },
      selector: api.Deployment,
      ingress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [{ peer: props.gateway.Deployment, ports: [NetworkPolicyPort.tcp(port)] }],
      },
      egress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          {
            peer: Pods.select(this, "dns-pods", {
              namespaces: Namespaces.select(this, "dns-ns", {
                labels: { "kubernetes.io/metadata.name": "kube-system" },
              }),
              labels: { "k8s-app": "kube-dns" },
            }),
            ports: [NetworkPolicyPort.udp(53), NetworkPolicyPort.tcp(53)],
          },
          {
            // Obsidian's servers, and npm and GitHub for the install.
            peer: NetworkPolicyIpBlock.ipv4(this, "internet", "0.0.0.0/0", [
              "10.0.0.0/8",
              "100.64.0.0/10",
              "169.254.0.0/16",
              "172.16.0.0/12",
              "192.168.0.0/16",
            ]),
            ports: [NetworkPolicyPort.tcp(443)],
          },
        ],
      },
    });
  }
}
