import { readFileSync } from "fs";
import { join } from "path";
import { Chart, Size } from "cdk8s";
import {
  Capability,
  ConfigMap,
  Cpu,
  DeploymentStrategy,
  EnvValue,
  ImagePullPolicy,
  PersistentVolumeAccessMode,
  PersistentVolumeClaim,
  Probe,
  Secret,
  Service,
  ServiceAccount,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { Certificate } from "../../imports/cert-manager.io";
import { KubeClusterRole, KubeClusterRoleBinding } from "../../imports/k8s";
import { AppPlus } from "../../lib/app-plus";
import {
  CLUSTER_ISSUER,
  KUBECTL_IMAGE_VERSION,
  NONROOT_SECURITY_CONTEXT_UID,
  RELOADER_ENABLED,
} from "../../lib/consts";
import { GeneratedSecret, OpenBaoSecret } from "../../lib/secrets";
import { StorageClass } from "../../lib/volume";

// renovate: datasource=docker depName=python
const bridgeVersion = "3.15-slim";

export const GATEWAY_IMAGE = "docker.io/library/caddy";
export const GATEWAY_NAME = "gateway";
const LOGIN_PORT = 8443;
// Listeners in the Caddyfile. Only Hermes gets these.
export const GATEWAY_HERMES_PORTS = [8080, 8081, 8082, 8083, LOGIN_PORT];
export const GATEWAY_ALERT_PORT = 8090;
// Hermes resolves the first to the second (app.ts) and gets authentik's OIDC
// endpoints, without everything else behind Traefik. A hosts entry needs a fixed
// address, and this one is in the range Kubernetes keeps for those.
export const LOGIN_HOST = "login.cmdcentral.xyz";
export const LOGIN_IP = "10.43.0.53";

export interface GatewayProps {
  readonly namespace: string;
  readonly hermesWebhookUpstream: string;
  readonly webhookSecret: GeneratedSecret;
  readonly telegram: OpenBaoSecret;
  readonly telegramUser: string;
  readonly telegramThread: string;
}

/**
 * The only way Hermes reaches the homelab or uses a credential. See the
 * Caddyfile for why it exists and what it allows.
 */
export class Gateway extends Chart {
  public readonly app: AppPlus;

  constructor(scope: Construct, id: string, props: GatewayProps) {
    super(scope, id, { namespace: props.namespace });

    // Raw rules rather than cdk8s-plus ClusterRole, which wants a typed
    // resource object per entry; most of these are CRDs. Spelled out rather
    // than bound to the built-in `view`, which includes ConfigMaps, and some
    // of those carry credentials.
    const role = new KubeClusterRole(this, "cluster-role", {
      metadata: { name: "hermes-gateway" },
      rules: [
        {
          apiGroups: [""],
          resources: [
            "endpoints",
            "events",
            "namespaces",
            "nodes",
            "persistentvolumeclaims",
            "persistentvolumes",
            "pods",
            "pods/log",
            "resourcequotas",
            "services",
          ],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: [
            "apps",
            "autoscaling",
            "batch",
            "discovery.k8s.io",
            "events.k8s.io",
            "metrics.k8s.io",
            "networking.k8s.io",
            "policy",
            "storage.k8s.io",
          ],
          resources: ["*"],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: ["argoproj.io"],
          resources: ["applications"],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: ["cert-manager.io"],
          resources: ["certificates", "certificaterequests"],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: ["external-secrets.io"],
          resources: ["externalsecrets", "clustersecretstores"],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: ["postgresql.cnpg.io"],
          resources: ["backups", "clusters", "poolers", "scheduledbackups"],
          verbs: ["get", "list", "watch"],
        },
        {
          apiGroups: ["velero.io"],
          resources: ["backups", "backupstoragelocations", "restores", "schedules"],
          verbs: ["get", "list", "watch"],
        },
      ],
    });
    const serviceAccount = new ServiceAccount(this, "service-account", {
      metadata: { name: GATEWAY_NAME, namespace: props.namespace },
    });
    new KubeClusterRoleBinding(this, "cluster-role-binding", {
      metadata: { name: "hermes-gateway" },
      roleRef: {
        apiGroup: "rbac.authorization.k8s.io",
        kind: "ClusterRole",
        name: role.name,
      },
      subjects: [{ kind: "ServiceAccount", name: serviceAccount.name, namespace: props.namespace }],
    });

    // Every token here should be read-only where the service has such a thing.
    // A field holding "unset" just makes that integration answer 401.
    const secrets = new OpenBaoSecret(this, "secrets", {
      name: "gateway",
      namespace: props.namespace,
      keys: [
        "BAMBUDDY_API_KEY",
        "FASTMAIL_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "MEALIE_TOKEN",
        "PRINT_DIS_TOKEN",
        "SEERR_API_KEY",
        "TASKS_CLIENT_ID",
        "TASKS_CLIENT_SECRET",
      ],
      refs: {
        CLOUDFLARE_ACCOUNT_ID: { path: "_all/cloudflare-account-id", property: "value" },
        HASS_TOKEN: { path: "metrics/hass-bearer-token", property: "token" },
        HINDSIGHT_API_KEY: {
          path: "hindsight/secrets",
          property: "HINDSIGHT_API_TENANT_API_KEY",
        },
        LIDARR_API_KEY: { path: "media/lidarr-api", property: "APIKEY" },
        RADARR_API_KEY: { path: "media/radarr-api", property: "APIKEY" },
        SABNZBD_API_KEY: { path: "media/sabnzbd-api", property: "APIKEY" },
        SONARR_API_KEY: { path: "media/sonarr-api", property: "APIKEY" },
        WORKERS_AI_TOKEN: { path: "hindsight/secrets", property: "HINDSIGHT_API_LLM_API_KEY" },
      },
    });

    const config = new ConfigMap(this, "config", {
      metadata: { name: "gateway-config", namespace: props.namespace },
      data: { Caddyfile: readFileSync(join(__dirname, "Caddyfile"), "utf-8") },
    });

    // For the :8443 listener, which has to answer as authentik's hostname: OIDC
    // clients reject any other issuer, and Hermes won't use one without TLS.
    new Certificate(this, "login-certificate", {
      metadata: { name: "login", namespace: props.namespace },
      spec: {
        dnsNames: [LOGIN_HOST],
        issuerRef: CLUSTER_ISSUER,
        secretName: "login-tls",
      },
    });

    const securityContext = NONROOT_SECURITY_CONTEXT_UID(1000, 1000);
    this.app = new AppPlus(this, "app", {
      name: GATEWAY_NAME,
      namespace: props.namespace,
      image: GATEWAY_IMAGE,
      annotations: RELOADER_ENABLED,
      ports: [
        { number: 8080, name: "homelab" },
        { number: 8081, name: "workers-ai" },
        { number: 8082, name: "hindsight" },
        { number: 8083, name: "fastmail" },
        { number: LOGIN_PORT, name: "login" },
        { number: GATEWAY_ALERT_PORT, name: "alerts" },
      ],
      resources: {
        cpu: { request: Cpu.millis(20) },
        memory: { request: Size.mebibytes(48), limit: Size.mebibytes(256) },
      },
      serviceAccountName: serviceAccount.name,
      // for the kubectl-proxy sidecar
      automountServiceAccount: true,
      securityContext: { ...securityContext, fsGroup: 1000 },
      // One poller for Telegram and one writer for the watch database.
      deploymentStrategy: DeploymentStrategy.recreate(),
      containerSecurityContext: {
        ...securityContext,
        readOnlyRootFilesystem: true,
        // The caddy binary carries this as a file capability, and the kernel
        // refuses to exec it if the bounding set doesn't have it.
        capabilities: { drop: [Capability.ALL], add: [Capability.NET_BIND_SERVICE] },
      },
      extraEnv: {
        HERMES_WEBHOOK_UPSTREAM: EnvValue.fromValue(props.hermesWebhookUpstream),
        ...secrets.toEnvValues(),
        ...props.webhookSecret.toEnvValues(),
      },
      extraVolumeMounts: [
        {
          volume: Volume.fromConfigMap(this, "config-vol", config),
          mountPath: "/etc/caddy",
          options: { readOnly: true },
        },
        {
          volume: Volume.fromSecret(
            this,
            "login-tls-vol",
            Secret.fromSecretName(this, "login-tls", "login-tls"),
          ),
          mountPath: "/certs",
          options: { readOnly: true },
        },
      ],
      readinessProbe: Probe.fromHttpGet("/healthz", { port: 8080 }),
      livenessProbe: Probe.fromHttpGet("/healthz", { port: 8080 }),
      disableIngress: true,
    });

    new Service(this, "login", {
      metadata: { name: "login", namespace: props.namespace },
      clusterIP: LOGIN_IP,
      selector: this.app.Deployment,
      ports: [{ name: "https", port: 443, targetPort: LOGIN_PORT }],
    });

    // Keeps the ServiceAccount token current, which Caddy can't: it reads env
    // once and the token rotates.
    this.app.Deployment.addContainer({
      name: "kubectl-proxy",
      image: `docker.io/rancher/kubectl:${KUBECTL_IMAGE_VERSION}`,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      args: [
        "proxy",
        "--address=127.0.0.1",
        "--port=8001",
        "--reject-methods=^(POST|PUT|PATCH|DELETE)$",
      ],
      securityContext: { ...securityContext, readOnlyRootFilesystem: true },
      resources: {
        cpu: { request: Cpu.millis(10) },
        memory: { request: Size.mebibytes(32), limit: Size.mebibytes(128) },
      },
    });

    const bridgeKeys = new OpenBaoSecret(this, "bridge-keys", {
      name: "bridge",
      namespace: props.namespace,
      keys: [
        "APPROVAL_BOT_TOKEN",
        "BAMBUDDY_CONTROL_API_KEY",
        "GITHUB_RETRY_TOKEN",
        "GITLAB_RETRY_TOKEN",
        "FASTMAIL_ADDRESS",
        "FASTMAIL_DRAFT_TOKEN",
        "FASTMAIL_SEND_TOKEN",
        "FASTMAIL_CALENDAR_URL",
        "FASTMAIL_SHARED_CALENDAR_URL",
        "FASTMAIL_CALDAV_PASSWORD",
        "FASTMAIL_INVITE_CALDAV_PASSWORD",
        "PAPERLESS_TOKEN",
        "HOMEBOX_API_KEY",
        "NETBOX_TOKEN",
        "LINKWARDEN_TOKEN",
        "MANYFOLD_CLIENT_ID",
        "MANYFOLD_CLIENT_SECRET",
      ],
    });
    const modules = [
      "approvals",
      "common",
      "energy",
      "everyday",
      "library_api",
      "mail",
      "notes",
      "privileged",
      "server",
      "tasks",
      "watches",
    ];
    const code = new ConfigMap(this, "bridge-code", {
      metadata: { name: "bridge-code", namespace: props.namespace },
      data: Object.fromEntries(
        modules.map((m) => [
          `${m}.py`,
          readFileSync(join(__dirname, "bridge", `${m}.py`), "utf-8"),
        ]),
      ),
    });
    const state = new PersistentVolumeClaim(this, "bridge-state", {
      metadata: { name: "bridge-state", namespace: props.namespace },
      storage: Size.gibibytes(1),
      accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
      storageClassName: StorageClass.CEPH_RBD,
    });
    const gatewayEnv = secrets.toEnvValues();
    const bridge = this.app.Deployment.addContainer({
      name: "bridge",
      image: `docker.io/library/python:${bridgeVersion}`,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      command: ["python3", "-Bu", "/bridge/server.py"],
      securityContext: { ...securityContext, readOnlyRootFilesystem: true },
      envVariables: {
        ...bridgeKeys.toEnvValues(),
        ...props.telegram.toEnvValues(),
        TELEGRAM_USER: EnvValue.fromValue(props.telegramUser),
        TELEGRAM_THREAD: EnvValue.fromValue(props.telegramThread),
        ...Object.fromEntries(
          [
            "HASS_TOKEN",
            "MEALIE_TOKEN",
            "PRINT_DIS_TOKEN",
            "SEERR_API_KEY",
            "TASKS_CLIENT_ID",
            "TASKS_CLIENT_SECRET",
            "SONARR_API_KEY",
            "RADARR_API_KEY",
            "LIDARR_API_KEY",
          ].map((key) => [key, gatewayEnv[key]]),
        ),
      },
      resources: {
        cpu: { request: Cpu.millis(10), limit: Cpu.units(1) },
        memory: { request: Size.mebibytes(48), limit: Size.mebibytes(256) },
      },
    });
    bridge.mount("/bridge", Volume.fromConfigMap(this, "bridge-vol", code), { readOnly: true });
    bridge.mount("/data", Volume.fromPersistentVolumeClaim(this, "state-vol", state));
  }
}
