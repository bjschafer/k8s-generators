import { readFileSync } from "fs";
import { join } from "path";
import { ApiObject, App, Chart, Duration, JsonPatch, Size } from "cdk8s";
import {
  Capability,
  ConfigMap,
  Cpu,
  DeploymentStrategy,
  EmptyDirMedium,
  EnvValue,
  ImagePullPolicy,
  Namespaces,
  NetworkPolicy,
  NetworkPolicyIpBlock,
  NetworkPolicyPort,
  NetworkPolicyTrafficDefault,
  PersistentVolumeAccessMode,
  PersistentVolumeClaim,
  Pods,
  Probe,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { Middleware } from "../../imports/traefik.io";
import { AppPlus } from "../../lib/app-plus";
import { NewArgoApp } from "../../lib/argo";
import {
  DEFAULT_APP_PROPS,
  DEFAULT_SECURITY_CONTEXT,
  INTERNAL_NETWORKS,
  KUBECTL_IMAGE_VERSION,
  NONROOT_SECURITY_CONTEXT_UID,
  RELOADER_ENABLED,
  RUNTIME_DEFAULT_SECCOMP,
  TZ,
} from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { GeneratedSecret, OpenBaoSecret } from "../../lib/secrets";
import { basename } from "../../lib/util";
import { StorageClass } from "../../lib/volume";
import { Obsidian } from "./obsidian";
import {
  Gateway,
  GATEWAY_ALERT_PORT,
  GATEWAY_HERMES_PORTS,
  GATEWAY_IMAGE,
  GATEWAY_NAME,
  LOGIN_HOST,
  LOGIN_IP,
} from "./gateway";

const namespace = basename(__dirname);
const name = namespace;
const app = new App(DEFAULT_APP_PROPS(namespace));

// Personal assistant over Telegram and its own web app
// (hermes-agent.nousresearch.com), on Workers AI. Its pod holds only its bot
// token and a search key; everything else goes through the gateway (Caddyfile,
// gateway.ts).
const image = "docker.io/nousresearch/hermes-agent";
// renovate: datasource=docker depName=ghcr.io/jqlang/jq
const jqVersion = "1.8.2";
const webhookPort = 8644;
// Also in config.yaml.
const webappPort = 9120;
// Telegram user id. A private chat's id is the user's id, so it's also where
// alerts and cron results go.
const telegramUser = "834388479";
// The Alerts topic in that chat. Replies in the root chat don't reach a session
// in topic mode. Also in config.yaml.
const telegramAlertsTopic = "466106";

NewArgoApp(name, {
  namespace: namespace,
  autoUpdate: {
    images: [
      {
        image: image,
        strategy: "semver",
        versionConstraint: "v1.x",
        // Leaves out the rc, canary, per-PR and -desktop tags.
        allowTags: "^v[0-9]+\\.[0-9]+\\.[0-9]+$",
      },
      {
        image: GATEWAY_IMAGE,
        strategy: "semver",
        versionConstraint: "2.x",
        allowTags: "^[0-9]+\\.[0-9]+\\.[0-9]+$",
      },
    ],
  },
});

// Its search tool calls Brave directly, so this one can't sit behind the
// gateway. The worst a leak costs is search quota.
const brave = new OpenBaoSecret(app, "brave", {
  name: "brave",
  namespace: namespace,
  keys: ["BRAVE_SEARCH_API_KEY"],
});

const webhookSecret = new GeneratedSecret(app, "webhook-secret", {
  name: "webhook-secret",
  namespace: namespace,
  data: { WEBHOOK_SECRET: {} },
});

const telegram = new OpenBaoSecret(app, "telegram", {
  name: "telegram",
  namespace: namespace,
  keys: ["TELEGRAM_BOT_TOKEN"],
});

const oidc = new OpenBaoSecret(app, "oidc", {
  name: "oidc",
  namespace: namespace,
  refs: {
    HERMES_DASHBOARD_OIDC_CLIENT_SECRET: {
      path: `${namespace}/authentik`,
      property: "client_secret",
    },
  },
});

const configChart = new Chart(app, "config", { namespace: namespace });
const skills = [
  "approval",
  "briefing",
  "correspondence",
  "energy",
  "entertainment",
  "everyday",
  "handoff",
  "homelab",
  "library",
  "notes",
  "operations",
  "printing",
  "tasks",
  "watches",
  "weather",
];
const config = new ConfigMap(configChart, "config", {
  metadata: { name: "hermes-config", namespace: namespace },
  data: {
    "config.yaml": readFileSync(join(__dirname, "config.yaml"), "utf-8"),
    "hindsight.json": readFileSync(join(__dirname, "hindsight.json"), "utf-8"),
    ...Object.fromEntries(
      skills.map((skill) => {
        const file = `${skill}-skill.md`;
        return [file, readFileSync(join(__dirname, file), "utf-8")];
      }),
    ),
    "SOUL.md": readFileSync(join(__dirname, "SOUL.md"), "utf-8"),
    // Run by a cron job, which lives on the volume like Hermes' other jobs.
    "snow_watch.py": readFileSync(join(__dirname, "snow/snow_watch.py"), "utf-8"),
    kubeconfig: JSON.stringify({
      apiVersion: "v1",
      kind: "Config",
      clusters: [{ name: "homelab", cluster: { server: `http://${GATEWAY_NAME}:8080/k8s` } }],
      contexts: [{ name: "homelab", context: { cluster: "homelab", user: "" } }],
      "current-context": "homelab",
    }),
  },
});
const dataVol = Volume.fromPersistentVolumeClaim(
  configChart,
  "data-vol",
  new PersistentVolumeClaim(configChart, "data", {
    metadata: { name: "data", namespace: namespace },
    accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
    storage: Size.gibibytes(10),
    storageClassName: StorageClass.CEPH_RBD,
  }),
);

const hermes = new AppPlus(app, `${name}-app`, {
  name: name,
  namespace: namespace,
  image: image,
  // Config files are subPath mounts, which never update in place.
  annotations: RELOADER_ENABLED,
  args: ["gateway", "run"],
  ports: [
    { number: webhookPort, name: "webhook" },
    { number: webappPort, name: "webapp" },
  ],
  resources: {
    cpu: { request: Cpu.millis(200), limit: Cpu.units(2) },
    // Chromium is most of the headroom.
    memory: { request: Size.mebibytes(768), limit: Size.gibibytes(4) },
  },
  // Starts as root to fix volume ownership, then runs everything, including
  // the agent's shell, as uid 10000. These are the capabilities that takes, plus
  // KILL: without it root can't pass a stop signal on to uid 10000, and every
  // restart ends in SIGKILL.
  containerSecurityContext: {
    ensureNonRoot: false,
    readOnlyRootFilesystem: false,
    seccompProfile: RUNTIME_DEFAULT_SECCOMP,
    capabilities: {
      drop: [Capability.ALL],
      add: [
        Capability.CHOWN,
        Capability.DAC_OVERRIDE,
        Capability.FOWNER,
        Capability.KILL,
        Capability.SETGID,
        Capability.SETUID,
      ],
    },
  },
  automountServiceAccount: false,
  enableServiceLinks: false,
  extraEnv: {
    TZ: EnvValue.fromValue(TZ),
    HOMELAB: EnvValue.fromValue(`http://${GATEWAY_NAME}:8080`),
    KUBECONFIG: EnvValue.fromValue("/opt/homelab/kubeconfig"),
    TELEGRAM_ALLOWED_USERS: EnvValue.fromValue(telegramUser),
    TELEGRAM_HOME_CHANNEL: EnvValue.fromValue(telegramUser),
    TELEGRAM_CRON_THREAD_ID: EnvValue.fromValue(telegramAlertsTopic),
    ...telegram.toEnvValues(),
    ...brave.toEnvValues(),
    ...webhookSecret.toEnvValues(),
    ...oidc.toEnvValues(),
  },
  configmapMounts: [
    ["config.yaml", "/etc/hermes/config.yaml"],
    ["SOUL.md", "/opt/data/SOUL.md"],
    ["hindsight.json", "/opt/data/.hindsight/config.json"],
    // Not skills.external_dirs: Hermes ignores that key in managed scope.
    ...skills.map((skill) => [`${skill}-skill.md`, `/opt/data/skills/${skill}/SKILL.md`]),
    // Cron only runs scripts from this directory.
    ["snow_watch.py", "/opt/data/scripts/snow_watch.py"],
    ["kubeconfig", "/opt/homelab/kubeconfig"],
  ].map(([key, mountPath]) => ({ name: config.name, mountPath: mountPath, subPath: key })),
  extraVolumeMounts: [
    { volume: dataVol, mountPath: "/opt/data" },
    {
      volume: Volume.fromEmptyDir(configChart, "shm", "shm", {
        medium: EmptyDirMedium.MEMORY,
        sizeLimit: Size.gibibytes(1),
      }),
      mountPath: "/dev/shm",
    },
  ],
  readinessProbe: Probe.fromHttpGet("/health", { port: webhookPort }),
  livenessProbe: Probe.fromHttpGet("/health", {
    port: webhookPort,
    periodSeconds: Duration.seconds(30),
    failureThreshold: 5,
  }),
  // The first boot installs the Hindsight plugin and its dependencies.
  startupProbe: Probe.fromHttpGet("/health", {
    port: webhookPort,
    periodSeconds: Duration.seconds(10),
    failureThreshold: 60,
  }),
  // Lets a running turn finish and unsent memories get written out. Has to stay
  // above restart_drain_timeout in config.yaml.
  terminationGracePeriod: Duration.seconds(60),
  // Two gateways on one volume would corrupt its databases. AppPlus only infers
  // this for claims it creates itself.
  deploymentStrategy: DeploymentStrategy.recreate(),
  ingressHosts: [{ host: `${name}.cmdcentral.xyz`, port: webappPort }],
});
hermes.Deployment.addHostAlias({ ip: LOGIN_IP, hostnames: [LOGIN_HOST] });

// Being signed in amounts to a shell in this pod, so guest and IoT devices don't
// even get the login page. Outside the LAN, Cloudflare Access is in front.
// Base cdk8s: Middleware is a traefik CRD with no cdk8s-plus equivalent.
const internalOnly = new Middleware(new Chart(app, "internal-only"), "middleware", {
  metadata: { name: "internal-only", namespace: namespace },
  spec: { ipAllowList: { sourceRange: INTERNAL_NETWORKS } },
});
hermes.Ingress!.metadata.addAnnotation(
  "traefik.ingress.kubernetes.io/router.middlewares",
  `${namespace}-${internalOnly.name}@kubernetescrd`,
);

// Binaries Hermes' image doesn't ship, copied out of their own images.
const tools = [
  {
    name: "kubectl",
    image: `docker.io/rancher/kubectl:${KUBECTL_IMAGE_VERSION}`,
    path: "bin/kubectl",
  },
  { name: "jq", image: `ghcr.io/jqlang/jq:${jqVersion}`, path: "jq" },
];
const toolsVol = Volume.fromEmptyDir(configChart, "tools", "tools");

hermes.Deployment.addInitContainer({
  name: "setup",
  image: image,
  imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
  command: [
    "sh",
    "-ec",
    // The subPath mounts would otherwise make the kubelet create skills/ and
    // scripts/ as root, and Hermes could neither unpack its bundled skills nor
    // write its own.
    `install -d -o 10000 -g 10000 /opt/data /opt/data/skills /opt/data/scripts
install -m 0755 ${tools.map((tool) => `/images/${tool.name}/${tool.path}`).join(" ")} /tools/`,
  ],
  securityContext: {
    ...DEFAULT_SECURITY_CONTEXT,
    user: 0,
    group: 0,
    capabilities: {
      drop: [Capability.ALL],
      add: [Capability.CHOWN, Capability.DAC_OVERRIDE, Capability.FOWNER],
    },
  },
  volumeMounts: [
    { path: "/opt/data", volume: dataVol },
    { path: "/tools", volume: toolsVol },
  ],
  resources: {
    cpu: { request: Cpu.millis(10) },
    memory: { request: Size.mebibytes(16), limit: Size.mebibytes(128) },
  },
});
for (const tool of tools) {
  hermes.Deployment.containers[0].mount(`/usr/local/bin/${tool.name}`, toolsVol, {
    subPath: tool.name,
    readOnly: true,
  });
}

// cdk8s-plus has no image volumes. They're mounted whole, and only for the
// copy, because containerd rejects a subPath that names a file.
ApiObject.of(hermes.Deployment).addJsonPatch(
  ...tools.flatMap((tool) => [
    JsonPatch.add("/spec/template/spec/volumes/-", {
      name: `${tool.name}-image`,
      image: { reference: tool.image, pullPolicy: "IfNotPresent" },
    }),
    JsonPatch.add("/spec/template/spec/initContainers/0/volumeMounts/-", {
      name: `${tool.name}-image`,
      mountPath: `/images/${tool.name}`,
      readOnly: true,
    }),
  ]),
);

// Hermes' own image, for its Python: this shares the volume, so it has to run
// on the same node anyway.
const topics = hermes.Deployment.addContainer({
  name: "topics",
  image: image,
  imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
  command: ["python3", "-Bu", "/topics/topics.py"],
  securityContext: { ...NONROOT_SECURITY_CONTEXT_UID(10000, 10000), readOnlyRootFilesystem: true },
  envVariables: {
    ...telegram.toEnvValues(),
    TELEGRAM_USER: EnvValue.fromValue(telegramUser),
    TELEGRAM_THREAD: EnvValue.fromValue(telegramAlertsTopic),
  },
  resources: {
    cpu: { request: Cpu.millis(5), limit: Cpu.millis(500) },
    memory: { request: Size.mebibytes(24), limit: Size.mebibytes(128) },
  },
});
topics.mount("/opt/data", dataVol);
topics.mount(
  "/topics",
  Volume.fromConfigMap(
    configChart,
    "topics-vol",
    new ConfigMap(configChart, "topics", {
      metadata: { name: "topics-code", namespace: namespace },
      data: { "topics.py": readFileSync(join(__dirname, "topics/topics.py"), "utf-8") },
    }),
  ),
  { readOnly: true },
);

const gateway = new Gateway(app, "gateway", {
  namespace: namespace,
  hermesWebhookUpstream: `${name}:${webhookPort}`,
  webhookSecret: webhookSecret,
  telegram: telegram,
  telegramUser: telegramUser,
  telegramThread: telegramAlertsTopic,
});
new Obsidian(app, "obsidian", { namespace, gateway: gateway.app });

/**
 * What makes the gateway the only way in. Several apps trust the pod network
 * (the *arrs skip their login for it) and Moonraker trusts the whole LAN, so
 * without this a prompt-injected Hermes could go around the gateway and write.
 */
class HermesNetworkPolicies extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id, { namespace: namespace });

    const dns = Pods.select(this, "dns-pods", {
      namespaces: Namespaces.select(this, "dns-ns", {
        labels: { "kubernetes.io/metadata.name": "kube-system" },
      }),
      labels: { "k8s-app": "kube-dns" },
    });

    new NetworkPolicy(this, "hermes", {
      metadata: { name: name, namespace: namespace },
      selector: hermes.Deployment,
      ingress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          { peer: gateway.app.Deployment, ports: [NetworkPolicyPort.tcp(webhookPort)] },
          {
            peer: Pods.select(this, "traefik-pods", {
              namespaces: Namespaces.select(this, "traefik-ns", {
                labels: { "kubernetes.io/metadata.name": "kube-system" },
              }),
              labels: { "app.kubernetes.io/name": "traefik" },
            }),
            ports: [NetworkPolicyPort.tcp(webappPort)],
          },
        ],
      },
      egress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          { peer: dns, ports: [NetworkPolicyPort.udp(53), NetworkPolicyPort.tcp(53)] },
          {
            peer: gateway.app.Deployment,
            ports: GATEWAY_HERMES_PORTS.map((port) => NetworkPolicyPort.tcp(port)),
          },
          {
            // Telegram, and the web for its browser.
            peer: NetworkPolicyIpBlock.ipv4(this, "internet", "0.0.0.0/0", [
              "10.0.0.0/8",
              "100.64.0.0/10",
              "169.254.0.0/16",
              "172.16.0.0/12",
              "192.168.0.0/16",
            ]),
          },
        ],
      },
    });

    new NetworkPolicy(this, "gateway", {
      metadata: { name: GATEWAY_NAME, namespace: namespace },
      selector: gateway.app.Deployment,
      ingress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          {
            peer: hermes.Deployment,
            ports: GATEWAY_HERMES_PORTS.map((port) => NetworkPolicyPort.tcp(port)),
          },
          {
            peer: Pods.select(this, "alertmanager-pods", {
              namespaces: Namespaces.select(this, "metrics-ns", {
                labels: { "kubernetes.io/metadata.name": "metrics" },
              }),
              labels: { "app.kubernetes.io/name": "vmalertmanager" },
            }),
            ports: [NetworkPolicyPort.tcp(GATEWAY_ALERT_PORT)],
          },
        ],
      },
    });
  }
}

new HermesNetworkPolicies(app, "network-policies");

app.synth();

NewKustomize(app.outdir);
