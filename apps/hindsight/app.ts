import { App, Duration, Size } from "cdk8s";
import { Cpu, DeploymentStrategy, EnvValue, Probe } from "cdk8s-plus-34";
import { IntOrString } from "../../imports/k8s";
import { AppPlus } from "../../lib/app-plus";
import { NewArgoApp } from "../../lib/argo";
import { DEFAULT_APP_PROPS, NONROOT_SECURITY_CONTEXT_UID } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { WellKnownLabels } from "../../lib/labels";
import { CmdcentralServiceMonitor } from "../../lib/monitoring/victoriametrics";
import { OpenBaoSecret } from "../../lib/secrets";
import { AuthentikIngressRoute } from "../../lib/traefik";
import { basename } from "../../lib/util";
import { createAppDatabaseSecret } from "../postgres/database-provisioning";

const namespace = basename(__dirname);
const name = namespace;
const app = new App(DEFAULT_APP_PROPS(namespace));

// Agent long-term memory, shared by omp on every machine (memory.backend:
// hindsight). The standalone image runs the API and the control plane UI in
// one container, the same as `docker run` upstream.
const image = "ghcr.io/vectorize-io/hindsight";
// The major line the updater is allowed to follow; Renovate watches it for 2.
// renovate: datasource=docker depName=ghcr.io/vectorize-io/hindsight
const majorVersion = "1";
const apiPort = 8888;
const uiPort = 9999;
// Whole cores, and also the thread count for the local models (see
// OMP_NUM_THREADS below), so the two can't drift apart.
const cpuLimit = 2;

// Named for what is served, not the product (see apps/bookorbit/app.ts). The
// API is guarded by its own bearer key, which omp sends; the UI has no auth
// worth the name, so it sits behind authentik instead.
const apiHost = "memory-api.cmdcentral.xyz";
const uiHost = "memory.cmdcentral.xyz";

const labels = { [WellKnownLabels.Instance]: name };

NewArgoApp(name, {
  namespace: namespace,
  autoUpdate: {
    images: [
      {
        image: image,
        strategy: "semver",
        versionConstraint: `${majorVersion}.x`,
      },
    ],
  },
});

// Database and role are declared in apps/postgres/databases.ts, on the
// `immich` cluster for its pgvector -- see the comment on the registry entry.
const dbCreds = createAppDatabaseSecret(app, name);

// In OpenBao rather than generated: the API key also has to be known by every
// omp client, and the LLM credentials are an upstream Cloudflare token.
// kv/kubernetes/hindsight/secrets needs these three fields before first sync.
const secrets = new OpenBaoSecret(app, "secrets", {
  name: "secrets",
  namespace: namespace,
  keys: ["HINDSIGHT_API_TENANT_API_KEY", "HINDSIGHT_API_LLM_BASE_URL", "HINDSIGHT_API_LLM_API_KEY"],
  refs: {
    // The control plane is just another API client, so it presents the same key.
    HINDSIGHT_CP_DATAPLANE_API_KEY: {
      path: `${namespace}/secrets`,
      property: "HINDSIGHT_API_TENANT_API_KEY",
    },
  },
});

const hindsight = new AppPlus(app, name, {
  name: name,
  namespace: namespace,
  image: image,
  labels: labels,
  // image ships USER hindsight, uid/gid 1000
  securityContext: NONROOT_SECURITY_CONTEXT_UID(1000, 1000),
  containerSecurityContext: NONROOT_SECURITY_CONTEXT_UID(1000, 1000),
  // The full image (~4.5 GB) runs the embedder and the cross-encoder reranker
  // on CPU, and the reranker is the slow step of every recall. Not a Pi job.
  limitToAMD64: true,
  resources: {
    cpu: {
      request: Cpu.millis(250),
      limit: Cpu.units(cpuLimit),
    },
    memory: {
      // Upstream: idle RSS settles around 0.8-1.0 GiB with the local models
      // loaded, 1.2-1.5 GiB under load.
      request: Size.mebibytes(1536),
      limit: Size.gibibytes(3),
    },
  },
  ports: [apiPort, uiPort],
  extraEnv: {
    // Must precede HINDSIGHT_API_DATABASE_URL so the `$(...)` expansion can see it.
    HINDSIGHT_DB_PASSWORD: EnvValue.fromSecretValue({
      secret: dbCreds.secret,
      key: "password",
    }),
    // Direct to the primary: the immich cluster has no pooler.
    HINDSIGHT_API_DATABASE_URL: EnvValue.fromValue(
      `postgresql://${name}:$(HINDSIGHT_DB_PASSWORD)@immich-rw.postgres.svc.cluster.local:5432/${name}`,
    ),
    // The default of 100 is far past the role's connection limit
    // (DEFAULT_CONNECTION_LIMIT in apps/postgres/databases.ts), and would turn
    // a busy moment into failed logins rather than queued queries.
    HINDSIGHT_API_DB_POOL_MAX_SIZE: EnvValue.fromValue("20"),

    // Every request to /v1 must carry `Authorization: Bearer <key>`.
    // /health and /metrics stay open, which the probes and the scrape rely on.
    HINDSIGHT_API_TENANT_EXTENSION: EnvValue.fromValue(
      "hindsight_api.extensions.builtin.tenant:ApiKeyTenantExtension",
    ),

    // Workers AI through the AI Gateway, OpenAI-compatible. Every Hindsight
    // call is a structured-output reply to a JSON schema. Of the Workers AI
    // models tried against a retain-shaped strict schema, DeepSeek V4.1 Flash
    // was the fastest to return valid output and extracted the most useful
    // facts; gpt-oss-120b was terse, gpt-oss-20b broke the schema outright,
    // and Qwen/Gemma took 30s-2min for the same reply.
    HINDSIGHT_API_LLM_PROVIDER: EnvValue.fromValue("openai"),
    HINDSIGHT_API_LLM_MODEL: EnvValue.fromValue("@cf/deepseek-ai/deepseek-v4.1-flash-1017"),
    // Grammar-enforced json_schema (strict: true) rather than schema-in-prompt
    // plus json_object; the model honoured it in testing.
    HINDSIGHT_API_LLM_STRICT_SCHEMA: EnvValue.fromValue("true"),
    // Workers AI enforces a requests-per-minute limit (429, code 3021), and
    // the default of 32 concurrent LLM calls blew through it on the first bulk
    // import. Upstream's recipe for a rate-limited provider: a small global
    // cap, with retain and consolidation held below it so live recall and
    // reflect keep a free slot.
    HINDSIGHT_API_LLM_MAX_CONCURRENT: EnvValue.fromValue("4"),
    HINDSIGHT_API_RETAIN_LLM_MAX_CONCURRENT: EnvValue.fromValue("2"),
    HINDSIGHT_API_CONSOLIDATION_LLM_MAX_CONCURRENT: EnvValue.fromValue("1"),
    // 2+4+8+16+32s of backoff outlasts a one-minute rate window, where the
    // default (3 retries from 1s) gives up after 7.
    HINDSIGHT_API_LLM_MAX_RETRIES: EnvValue.fromValue("5"),
    HINDSIGHT_API_LLM_INITIAL_BACKOFF: EnvValue.fromValue("2"),

    // Claimed tasks are tracked under the worker's id, which defaults to the
    // hostname. A pod's changes on every restart, which would strand whatever
    // it was working on under an id nothing answers to anymore.
    HINDSIGHT_API_WORKER_ID: EnvValue.fromValue(name),

    // torch sizes its thread pool from the node's cores (12), not the cgroup
    // quota, so the reranker burned the whole 2-CPU quota in a fraction of
    // each CFS period and sat throttled for the rest: 45% of periods were
    // throttled and one recall spent 79s reranking 138 candidates.
    OMP_NUM_THREADS: EnvValue.fromValue(`${cpuLimit}`),
    // The default local reranker, hindsight-ai/hs-rerank-1, is a large
    // XLM-RoBERTa cross-encoder; FlashRank's MiniLM is a small ONNX one built
    // for CPU, already in the image (it downloads its model on first use).
    HINDSIGHT_API_RERANKER_PROVIDER: EnvValue.fromValue("flashrank"),
    // Even so, a recall took ~70s: the worker VMs present an Ivy Bridge CPU
    // (AVX, no AVX2/FMA), about 10x slower at this than a modern core. On top
    // of that, FlashRank pads each batch to its longest passage, and recall
    // candidates vary from ~40 to ~1200 characters. Benchmarked on 300 real
    // candidates, batch 1 was 4x faster than the default 32, and 100
    // candidates instead of 300 keeps a recall well inside omp's 30s timeout.
    // Revisit both if the VMs' CPU type changes.
    HINDSIGHT_API_RERANKER_FLASHRANK_BATCH_SIZE: EnvValue.fromValue("1"),
    HINDSIGHT_API_RERANKER_MAX_CANDIDATES: EnvValue.fromValue("100"),

    ...secrets.toEnvValues(),
  },
  // Upstream wants up to 60s to hand in-flight tasks back on SIGTERM.
  terminationGracePeriod: Duration.seconds(75),
  // HINDSIGHT_API_WORKER_ID is fixed, and two live workers under one id would
  // each treat the other's claimed tasks as their own. A rolling update runs
  // old and new side by side, so the old pod has to be gone first.
  deploymentStrategy: DeploymentStrategy.recreate(),
  // /health checks the database, so it gates traffic; /health/live does not,
  // so a database blip never restarts the pod.
  livenessProbe: Probe.fromHttpGet("/health/live", { port: apiPort }),
  readinessProbe: Probe.fromHttpGet("/health", { port: apiPort }),
  // Migrations run on boot, and loading the local models takes a while on
  // CPU. Upstream's own watchdog gives startup 300s; match it.
  startupProbe: Probe.fromHttpGet("/health/live", {
    port: apiPort,
    periodSeconds: Duration.seconds(10),
    failureThreshold: 30,
  }),
  ingressHosts: [{ host: apiHost, port: apiPort }],
});

new AuthentikIngressRoute(app, `${name}-ui`, {
  namespace: namespace,
  hostname: uiHost,
  upstreamService: {
    name: hindsight.Service!.name,
    port: IntOrString.fromNumber(uiPort),
  },
  tlsSecretName: `${name}-ui-tls`,
  createCertificate: true,
});

new CmdcentralServiceMonitor(app, "metrics", {
  name: name,
  namespace: namespace,
  matchLabels: labels,
  // /metrics is served on the API port, which AppPlus names `http`.
  portName: "http",
});

app.synth();

NewKustomize(app.outdir);
