import { readFileSync } from "fs";
import { join } from "path";
import { Chart, Size } from "cdk8s";
import {
  Capability,
  ConfigMap,
  Cpu,
  EnvValue,
  ImagePullPolicy,
  Probe,
  ServiceAccount,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { KubeClusterRole, KubeClusterRoleBinding } from "../../imports/k8s";
import { AppPlus } from "../../lib/app-plus";
import {
  KUBECTL_IMAGE_VERSION,
  NONROOT_SECURITY_CONTEXT_UID,
  RELOADER_ENABLED,
} from "../../lib/consts";
import { GeneratedSecret, OpenBaoSecret } from "../../lib/secrets";

export const GATEWAY_IMAGE = "docker.io/library/caddy";
export const GATEWAY_NAME = "gateway";
// Listeners in the Caddyfile. Only Hermes gets the first four.
export const GATEWAY_HERMES_PORTS = [8080, 8081, 8082, 8083];
export const GATEWAY_ALERT_PORT = 8090;

export interface GatewayProps {
  readonly namespace: string;
  readonly hermesWebhookUpstream: string;
  readonly webhookSecret: GeneratedSecret;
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
        { number: GATEWAY_ALERT_PORT, name: "alerts" },
      ],
      resources: {
        cpu: { request: Cpu.millis(20) },
        memory: { request: Size.mebibytes(48), limit: Size.mebibytes(256) },
      },
      serviceAccountName: serviceAccount.name,
      // for the kubectl-proxy sidecar
      automountServiceAccount: true,
      securityContext: securityContext,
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
      ],
      readinessProbe: Probe.fromHttpGet("/healthz", { port: 8080 }),
      livenessProbe: Probe.fromHttpGet("/healthz", { port: 8080 }),
      disableIngress: true,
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
  }
}
