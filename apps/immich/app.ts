import { App, Duration, Size } from "cdk8s";
import { Cpu, EnvValue, PersistentVolumeAccessMode, Probe, Volume } from "cdk8s-plus-34";
import { basename } from "path";
import { Quantity } from "../../imports/k8s";
import { AppPlus } from "../../lib/app-plus";
import { ArgoUpdaterImageProps, NewArgoApp } from "../../lib/argo";
import { BACKUP_ANNOTATION_EXCLUDE, DEFAULT_APP_PROPS } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { WellKnownLabels } from "../../lib/labels";
import { CmdcentralServiceMonitor } from "../../lib/monitoring/victoriametrics";
import { NFSVolumeContainer } from "../../lib/nfs";
import { OpenBaoSecret } from "../../lib/secrets";
import { Valkey, VALKEY_VERSION } from "../../lib/valkey";
import { StorageClass } from "../../lib/volume";

const namespace = basename(__dirname);
const app = new App(DEFAULT_APP_PROPS(namespace));

// immich publishes a tag per build -- immich-server alone carries 25k+ of
// them. A `semver` strategy has to page that entire tag list on every
// reconcile, which GHCR answers with `toomanyrequests`, so the updater errored
// hourly and never moved the image off whatever it last resolved. This is a
// volume problem, not an auth one: anonymous tag listing succeeds, there is
// just far too much of it.
//
// Upstream keeps each major tag (`v4`) pointed at the newest release in that
// line, so following it by digest gets patch-within-major behaviour at one
// manifest request per image instead of 25+ paginated tag-list calls. Moving
// to the next major stays deliberate and manual, which suits an app that
// runs database migrations on upgrade.
// renovate: datasource=docker depName=ghcr.io/immich-app/immich-server
const majorTag = "v4";

const images = {
  MACHINE_LEARNING: "ghcr.io/immich-app/immich-machine-learning",
  SERVER: "ghcr.io/immich-app/immich-server",
};

NewArgoApp(namespace, {
  namespace: namespace,
  autoUpdate: {
    images: [
      ...Object.values(images).map((image: string): ArgoUpdaterImageProps => {
        return {
          image: image,
          strategy: "digest",
          versionConstraint: majorTag,
        };
      }),
      // Pinned to its own tag, not immich's -- and lib/valkey.ts pulls
      // IfNotPresent off a floating minor tag, so without an entry here it is
      // frozen on the digest it first pulled.
      {
        image: "ghcr.io/valkey-io/valkey",
        versionConstraint: VALKEY_VERSION,
        strategy: "digest",
      },
    ],
  },
});

const nfsVol = new NFSVolumeContainer(app, "nfs-volume-container");
nfsVol.Add("nfs-media-pictures", {
  exportPath: "/warp/Media/Pictures",
});

const dbCreds = new OpenBaoSecret(app, "dbcreds", {
  name: "db-creds",
  namespace: namespace,
  keys: ["DB_PASSWORD"],
});

// Published by tf/authentik (local.kv_oauth2_clients). The rest of the OAuth
// config still lives in Immich's admin settings; this key overrides whatever
// secret is saved there. Both server workers need it, since upstream wants
// identical config env on every server container.
const oidc = new OpenBaoSecret(app, "authentik", {
  name: "authentik",
  namespace: namespace,
  refs: {
    IMMICH_CONFIG_OAUTH_CLIENT_SECRET: { property: "client_secret" },
  },
});

const valkey = new Valkey(app, "valkey", {
  name: "immich",
  namespace: namespace,
  version: VALKEY_VERSION,
  resources: {
    requests: {
      cpu: Quantity.fromString("100m"),
      memory: Quantity.fromString("128Mi"),
    },
    limits: {
      cpu: Quantity.fromString("400m"),
      // Baseline is ~15Mi, but immich v3's library-wide reprocessing bursts the
      // BullMQ job queue to ~125Mi+, pinning the old 128Mi limit and OOMKilling
      // valkey in a loop. Can't cap with maxmemory eviction (would drop jobs), so
      // give burst headroom instead. Should fall back to baseline once v3 drains.
      memory: Quantity.fromString("512Mi"),
    },
  },
});

const commonEnv: Record<string, EnvValue> = {
  // Since v3.4.2 immich passes IMMICH_HOST (default `::`) to the
  // OpenTelemetry Prometheus exporter, which builds its base URL as
  // `http://${host}:${port}/` without bracketing IPv6. `http://:::8082/` is
  // not a valid URL, so every scrape got a 400 and both metrics targets
  // went down. The cluster is IPv4-only, so bind everything (API and
  // exporters) to 0.0.0.0, which also yields a parseable base URL.
  IMMICH_HOST: EnvValue.fromValue("0.0.0.0"),
  REDIS_HOSTNAME: EnvValue.fromValue(valkey.Service!.name),
  REDIS_PORT: EnvValue.fromValue("6379"),
  REDIS_PASSWORD: valkey.passwordEnv,
  DB_DATABASE_NAME: EnvValue.fromValue("immich"),
  DB_HOSTNAME: EnvValue.fromValue("immich-rw.postgres.svc.cluster.local"),
  DB_PORT: EnvValue.fromValue("5432"),
  DB_USERNAME: EnvValue.fromValue("immich"),
  ...dbCreds.toEnvValues(),
};

const server = new AppPlus(app, "immich-server", {
  name: "immich-server",
  namespace: namespace,
  image: images.SERVER,
  resources: {
    cpu: {
      request: Cpu.millis(2000),
    },
    memory: {
      request: Size.gibibytes(1.5),
      limit: Size.gibibytes(4),
    },
  },
  ports: [2283],
  // The API only listens once migrations finish, and major upgrades can rewrite
  // and reindex the vector tables first (v4 converts them to halfvec, then
  // vacuums). Liveness alone would kill the pod about a minute in, so allow 10
  // minutes.
  startupProbe: Probe.fromHttpGet("/server-info/ping", {
    port: 2283,
    failureThreshold: 60,
    periodSeconds: Duration.seconds(10),
  }),
  livenessProbe: Probe.fromHttpGet("/server-info/ping", {
    port: 2283,
    initialDelaySeconds: Duration.seconds(30),
  }),
  readinessProbe: Probe.fromHttpGet("/server-info/ping", {
    port: 2283,
    initialDelaySeconds: Duration.seconds(30),
  }),
  monitoringConfig: {
    port: 8081,
  },
  extraEnv: {
    IMMICH_WORKERS_INCLUDE: EnvValue.fromValue("api"),
    ...oidc.toEnvValues(),
    IMMICH_TELEMETRY_INCLUDE: EnvValue.fromValue("all"),
    ...commonEnv,
  },
  extraIngressHosts: ["photos.cmdcentral.xyz"],
  labels: {
    [WellKnownLabels.Name]: "immich",
    [WellKnownLabels.Component]: "server",
  },
});

const nfsMount = Volume.fromPersistentVolumeClaim(
  app,
  "nfs-mount",
  nfsVol.Get("nfs-media-pictures").pvc,
);

// v4 recommends mounting /cache on the server for re-downloadable data (the
// first planned user is reverse geocoding). v4.0.0 doesn't read it yet, so an
// emptyDir on node-local disk is enough; revisit with a PVC once something
// downloads there, since an emptyDir refills on every pod start.
const cacheVol = Volume.fromEmptyDir(app, "cache", "cache", {
  sizeLimit: Size.gibibytes(5),
});

server.Deployment.addVolume(nfsMount);
server.Deployment.containers[0].mount("/opt/pictures", nfsMount);
server.Deployment.containers[0].mount("/usr/src/app/upload", nfsMount, {
  subPath: "immich",
});
server.Deployment.addVolume(cacheVol);
server.Deployment.containers[0].mount("/cache", cacheVol);

new AppPlus(app, "immich-machine-learning", {
  name: "immich-machine-learning",
  namespace: namespace,
  image: images.MACHINE_LEARNING,
  resources: {
    cpu: {
      request: Cpu.millis(1500),
    },
    memory: {
      request: Size.mebibytes(512),
      // v2 models are mmap'd from the cache PVC, so their pages count against
      // this limit. Prepared SigLIP2 alone is ~3.2G visual + ~3.7G textual;
      // at 4Gi they evicted each other and re-read from CephFS on every
      // switch, stalling /ping until liveness killed the pod. Anon memory is
      // only ~300-600Mi -- the rest is page cache for the full model set.
      limit: Size.gibibytes(8),
    },
  },
  extraEnv: {
    ...commonEnv,
    TRANSFORMERS_CACHE: EnvValue.fromValue("/cache"),
    // v3.3.0 JIT-compiled an optimized copy of each v1 model on first load,
    // holding both graphs in memory at once. For the 1.7GB SigLIP2 visual
    // model that blew through the 4Gi limit on every attempt, so it never
    // finished and OOMKilled on every smart-search load. v2 models ship
    // pre-optimized. v4 made `v2` the upstream default, but it stays explicit:
    // a v3 image (or a future default) must never silently fall back to
    // other models and re-download ~5G into the cache.
    MACHINE_LEARNING_MODEL_REVISION: EnvValue.fromValue("v2"),
  },
  ports: [3003],
  // The default 1s timeout is too tight while a model is being prepared or
  // paged in; /ping stalls briefly under that load without being unhealthy.
  livenessProbe: Probe.fromHttpGet("/ping", {
    port: 3003,
    timeoutSeconds: Duration.seconds(5),
  }),
  readinessProbe: Probe.fromHttpGet("/ping", {
    port: 3003,
    timeoutSeconds: Duration.seconds(5),
  }),
  disableIngress: true,
  volumes: [
    {
      name: "cache",
      mountPath: "/cache",
      props: {
        storageClassName: StorageClass.CEPHFS,
        accessModes: [PersistentVolumeAccessMode.READ_WRITE_MANY],
        // v2 models live alongside v1 under <model>/v2/, and each model also
        // gets a JIT-prepared copy under cpu/. SigLIP2 alone is ~5G downloaded
        // plus its prepared visual graph, which filled the old 10Gi.
        storage: Size.gibibytes(20),
      },
      labels: {
        [BACKUP_ANNOTATION_EXCLUDE]: "true",
      },
    },
  ],
  labels: {
    [WellKnownLabels.Name]: "immich",
    [WellKnownLabels.Component]: "machine-learning",
  },
});

const METRICS_PORT_CHECK = [
  "node",
  "-e",
  "require('net').connect(8082,'localhost').on('connect',()=>process.exit(0)).on('error',()=>process.exit(1))",
];

const microservices = new AppPlus(app, "immich-microservices", {
  name: "immich-microservices",
  namespace: namespace,
  image: images.SERVER,
  resources: {
    cpu: {
      request: Cpu.millis(2000),
    },
    memory: {
      request: Size.gibibytes(2),
      limit: Size.gibibytes(6),
    },
  },
  ports: [3001],
  monitoringConfig: {
    port: 8082,
  },
  // The microservices worker serves HTTP on a random port (listen(0)), so the
  // only fixed port is the OpenTelemetry Prometheus exporter on 8082. v3.4.0
  // bound that exporter to `localhost` only, so a TCP probe against the pod
  // IP was refused and the kubelet killed the worker every ~5 minutes. Probe
  // from inside the container instead; it works regardless of bind address.
  // The port also only opens once bootstrap finishes, and with schema drift
  // (geodata_places missing its pkey/indexes) bootstrap re-imports ~80k rows
  // first, so keep the startupProbe's 5 minute window.
  startupProbe: Probe.fromCommand(METRICS_PORT_CHECK, {
    failureThreshold: 30,
    periodSeconds: Duration.seconds(10),
    timeoutSeconds: Duration.seconds(5),
  }),
  livenessProbe: Probe.fromCommand(METRICS_PORT_CHECK, {
    timeoutSeconds: Duration.seconds(5),
  }),
  readinessProbe: Probe.fromCommand(METRICS_PORT_CHECK, {
    timeoutSeconds: Duration.seconds(5),
  }),
  extraEnv: {
    ...commonEnv,
    IMMICH_WORKERS_EXCLUDE: EnvValue.fromValue("api"),
    ...oidc.toEnvValues(),
    IMMICH_TELEMETRY_INCLUDE: EnvValue.fromValue("all"),
    ...dbCreds.toEnvValues(),
  },
  disableIngress: true,
  labels: {
    [WellKnownLabels.Name]: "immich",
    [WellKnownLabels.Component]: "microservices",
  },
});
microservices.Deployment.addVolume(nfsMount);
microservices.Deployment.containers[0].mount("/opt/pictures", nfsMount);
microservices.Deployment.containers[0].mount("/usr/src/app/upload", nfsMount, {
  subPath: "immich",
});
microservices.Deployment.addVolume(cacheVol);
microservices.Deployment.containers[0].mount("/cache", cacheVol);

new CmdcentralServiceMonitor(app, "server-monitoring", {
  name: "immich-server",
  namespace: namespace,
  matchLabels: {
    [WellKnownLabels.Name]: "immich",
    [WellKnownLabels.Component]: "server",
  },
});

new CmdcentralServiceMonitor(app, "microservices-monitoring", {
  name: "immich-microservices",
  namespace: namespace,
  matchLabels: {
    [WellKnownLabels.Name]: "immich",
    [WellKnownLabels.Component]: "microservices",
  },
});

app.synth();
NewKustomize(app.outdir);
