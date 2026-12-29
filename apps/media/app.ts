import { App, Chart, Duration, Size } from "cdk8s";
import { Cpu, EnvValue, Secret } from "cdk8s-plus-34";
import { Construct } from "constructs";
import { Certificate } from "../../imports/cert-manager.io";
import { Middleware } from "../../imports/traefik.io";
import { ArgoAppSource, ArgoUpdaterImageProps, NewArgoApp } from "../../lib/argo";
import {
  CLUSTER_ISSUER,
  DEFAULT_APP_PROPS,
  MEDIA_GID,
  MEDIA_UID,
  NONROOT_SECURITY_CONTEXT_UID,
} from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { Alert, PRIORITY } from "../../lib/monitoring/alerts";
import { MediaApp, MediaAppProps } from "../../lib/media-app";
import { NFSVolumeContainer } from "../../lib/nfs";
import { OpenBaoSecret } from "../../lib/secrets";
import { basename } from "../../lib/util";
import { CHECKRR_IMAGE, Checkrr } from "./checkrr";
import { KOMETA_IMAGE, Kometa } from "./kometa";
import { NAVIDROME_IMAGE, Navidrome } from "./navidrome";
import { GLUETUN_IMAGE, QBITTORRENT_IMAGE, QBittorrent } from "./qbittorrent";

export const namespace = basename(__dirname);
const app = new App(DEFAULT_APP_PROPS(namespace));

export const mediaLabel = { "app.kubernetes.io/instance": "media" };

const nfsVols = new NFSVolumeContainer(app, "nfs-volume-container");
nfsVols.Add("nfs-media-downloads", {
  exportPath: "/warp/Media/Downloads",
  metadata: {
    labels: {
      ...mediaLabel,
    },
  },
});
nfsVols.Add("nfs-media-music", {
  exportPath: "/warp/Media/Music",
  metadata: {
    labels: {
      ...mediaLabel,
    },
  },
});
nfsVols.Add("nfs-media-videos-movies", {
  exportPath: "/warp/Media/Videos/Movies",
  metadata: {
    labels: {
      ...mediaLabel,
    },
  },
});
nfsVols.Add("nfs-media-videos-tvshows", {
  exportPath: "/warp/Media/Videos/TVShows",
  metadata: {
    labels: {
      ...mediaLabel,
    },
  },
});

// Networks that may open the apps here that don't (reliably) ask for a login:
// the *arrs (see lanWithoutLogin), SABnzbd and checkrr, which have none, and
// Cleanuparr, whose settings API answered the DMZ without one. The DMZ can
// reach Traefik on 443, so "any private address" is too wide. Same list as the
// "Is Internal" policy in tf/authentik, plus pods. WARP clients arrive from a
// cloudflared connector (a pod, a node or infra2), so they're covered.
// Base cdk8s: Middleware is a traefik CRD with no cdk8s-plus equivalent.
const POD_NETWORK = "10.42.0.0/16";
const arrLanOnly = new Middleware(new Chart(app, "arr-lan-only"), "middleware", {
  metadata: {
    name: "arr-lan-only",
    namespace: namespace,
    labels: {
      ...mediaLabel,
    },
  },
  spec: {
    ipAllowList: {
      sourceRange: ["10.0.3.0/24", "10.0.10.0/24", "10.0.11.0/24", "10.0.30.0/24", POD_NETWORK],
    },
  },
});
const arrLanOnlyRef = `${namespace}-${arrLanOnly.name}@kubernetescrd`;

/**
 * Skip the *arr's own login on the LAN, and refuse everyone else.
 *
 * Since the fix for CVE-2026-30975 the *arrs refuse "Disabled for Local
 * Addresses" to any request carrying X-Forwarded-For from a proxy not listed
 * here, so LAN clients got the login page anyway. Traefik overwrites the header
 * for anything that isn't a pod (apps/traefik), so a LAN client can't spoof it.
 */
const lanWithoutLogin = (name: string): Pick<MediaAppProps, "extraEnv" | "ingressMiddleware"> => ({
  extraEnv: {
    [`${name.toUpperCase()}__SERVER__TRUSTEDNETWORKS`]: EnvValue.fromValue(POD_NETWORK),
  },
  ingressMiddleware: arrLanOnlyRef,
});

const mediaApps: Omit<MediaAppProps, "namespace" | "ingressSecret" | "resources">[] = [
  {
    name: "sonarr",
    port: 8989,
    image: "ghcr.io/linuxserver/sonarr:latest",
    ...lanWithoutLogin("sonarr"),
    nfsMounts: [
      {
        mountPoint: "/downloads",
        nfsConcreteVolume: nfsVols.Get("nfs-media-downloads"),
      },
      {
        mountPoint: "/tv",
        nfsConcreteVolume: nfsVols.Get("nfs-media-videos-tvshows"),
      },
    ],
    monitoringConfig: {
      enableExportarr: true,
      enableServiceMonitor: true,
      existingApiSecretName: "sonarr-api",
    },
  },
  {
    name: "radarr",
    port: 7878,
    image: "ghcr.io/linuxserver/radarr:latest",
    ...lanWithoutLogin("radarr"),
    nfsMounts: [
      {
        mountPoint: "/downloads",
        nfsConcreteVolume: nfsVols.Get("nfs-media-downloads"),
      },
      {
        mountPoint: "/movies",
        nfsConcreteVolume: nfsVols.Get("nfs-media-videos-movies"),
      },
    ],
    monitoringConfig: {
      enableExportarr: true,
      enableServiceMonitor: true,
      existingApiSecretName: "radarr-api",
    },
  },
  {
    name: "lidarr",
    port: 8686,
    image: "ghcr.io/linuxserver/lidarr:latest",
    ...lanWithoutLogin("lidarr"),
    nfsMounts: [
      {
        mountPoint: "/downloads",
        nfsConcreteVolume: nfsVols.Get("nfs-media-downloads"),
      },
      {
        mountPoint: "/music",
        nfsConcreteVolume: nfsVols.Get("nfs-media-music"),
      },
    ],
    monitoringConfig: {
      enableExportarr: true,
      enableServiceMonitor: true,
      existingApiSecretName: "lidarr-api",
    },
  },
  {
    name: "sabnzbd",
    port: 8080,
    image: "ghcr.io/linuxserver/sabnzbd:latest",
    ingressMiddleware: arrLanOnlyRef,
    nfsMounts: [
      {
        mountPoint: "/downloads",
        nfsConcreteVolume: nfsVols.Get("nfs-media-downloads"),
      },
    ],
    monitoringConfig: {
      enableExportarr: true,
      enableServiceMonitor: true,
      existingApiSecretName: "sabnzbd-api",
    },
  },
  {
    name: "prowlarr",
    port: 9696,
    image: "ghcr.io/linuxserver/prowlarr:latest",
    ...lanWithoutLogin("prowlarr"),
    monitoringConfig: {
      enableExportarr: false,
      enableServiceMonitor: false,
    },
  },
  {
    // Strikes and removes bad downloads from the *arr queues -- malware,
    // executables, stalled and failed imports -- then blocklists the release
    // and re-searches. Configured entirely in its web UI (which has its own
    // login); that state lives on the config PVC, not in git.
    name: "cleanuparr",
    port: 11011,
    image: "ghcr.io/cleanuparr/cleanuparr:latest",
    ingressMiddleware: arrLanOnlyRef,
    // Its entrypoint skips the PUID/PGID gosu dance when started non-root and
    // only needs /config writable.
    securityContext: {
      ...NONROOT_SECURITY_CONTEXT_UID(Number(MEDIA_UID), Number(MEDIA_GID)),
      fsGroup: Number(MEDIA_GID),
    },
    // It runs SQLite migrations before it binds its port, and an index build on
    // events.db takes ~30s cold from Ceph. Killing it mid-migration strands a row
    // in __EFMigrationsLock, and every later start then waits on that lock
    // forever without logging anything.
    probeOptions: { initialDelay: Duration.minutes(5) },
    monitoringConfig: {
      enableExportarr: false,
      enableServiceMonitor: false,
    },
  },
];

// exportarr API-key secrets, referenced by name via existingApiSecretName above
new OpenBaoSecret(app, "sonarr-api", {
  name: "sonarr-api",
  namespace: namespace,
  keys: ["APIKEY"],
});
new OpenBaoSecret(app, "radarr-api", {
  name: "radarr-api",
  namespace: namespace,
  keys: ["APIKEY"],
});
new OpenBaoSecret(app, "lidarr-api", {
  name: "lidarr-api",
  namespace: namespace,
  keys: ["APIKEY"],
});
new OpenBaoSecret(app, "sabnzbd-api", {
  name: "sabnzbd-api",
  namespace: namespace,
  keys: ["APIKEY"],
});

// referenced by name in navidrome.ts
new OpenBaoSecret(app, "navidrome-lastfm", {
  name: "navidrome-lastfm",
  namespace: namespace,
  keys: ["ND_LASTFM_APIKEY", "ND_LASTFM__SECRET"],
});

const ingressSecret = Secret.fromSecretName(app, "media-tls", "media-tls");

// Sized from 7-day peak working set. The .NET apps size their GC heap to the
// container limit, so a limit also keeps sonarr/lidarr from ballooning.
const memory: Record<string, { request: Size; limit: Size }> = {
  sonarr: { request: Size.gibibytes(1), limit: Size.gibibytes(3) },
  lidarr: { request: Size.mebibytes(512), limit: Size.mebibytes(1536) },
  radarr: { request: Size.mebibytes(512), limit: Size.gibibytes(1) },
  prowlarr: { request: Size.mebibytes(256), limit: Size.mebibytes(512) },
  sabnzbd: { request: Size.mebibytes(384), limit: Size.mebibytes(768) },
  cleanuparr: { request: Size.mebibytes(256), limit: Size.mebibytes(512) },
};

for (const mediaApp of mediaApps) {
  new MediaApp(app, {
    name: mediaApp.name,
    namespace: namespace,
    port: mediaApp.port,
    image: mediaApp.image,
    resources: {
      cpu: {
        request: Cpu.millis(250),
      },
      memory: memory[mediaApp.name] ?? { request: Size.mebibytes(256) },
    },
    extraHostnames: mediaApp.extraHostnames,
    nfsMounts: mediaApp.nfsMounts ?? [],
    configVolume: mediaApp.configVolume ?? {
      size: Size.gibibytes(5),
    },
    monitoringConfig: mediaApp.monitoringConfig,
    ingressSecret: ingressSecret,
    extraEnv: mediaApp.extraEnv,
    ingressMiddleware: mediaApp.ingressMiddleware,
    securityContext: mediaApp.securityContext,
    enableServiceLinks: mediaApp.enableServiceLinks,
    probeOptions: mediaApp.probeOptions,
    emptyDirMounts: mediaApp.emptyDirMounts,
  });
}

// create the ingress cert manually, for all the cnames
class MediaCert extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id);

    new Certificate(this, "cert", {
      metadata: {
        name: "media-tls",
        namespace: namespace,
        labels: {
          ...mediaLabel,
        },
      },
      spec: {
        secretName: ingressSecret.name,
        issuerRef: CLUSTER_ISSUER,
        dnsNames: [
          "music.cmdcentral.xyz",
          "navidrome.cmdcentral.xyz",
          "qbittorrent.cmdcentral.xyz",
          ...mediaApps.toSorted().map((props): string => {
            return `${props.name}.cmdcentral.xyz`;
          }),
        ],
      },
    });
  }
}
new MediaCert(app, "certs");

new Kometa(app, "kometa");
new Navidrome(app, "navidrome");
new Checkrr(app, "checkrr", {
  tv: nfsVols.Get("nfs-media-videos-tvshows"),
  movies: nfsVols.Get("nfs-media-videos-movies"),
  schedule: "0 4 * * *",
  reacquire: true,
  ingressMiddleware: arrLanOnlyRef,
});
new QBittorrent(app, "qbittorrent", {
  downloads: nfsVols.Get("nfs-media-downloads"),
  ingressSecret: ingressSecret,
});

new Alert(app, "alerts", {
  name: "media",
  rules: [
    {
      alert: "ArrDownloadClientUnavailable",
      // Replaces the *arrs' own "On Health Issue" notifications, which fire on every
      // VPN/WAN blip. Over 30 days every episode cleared within 6 minutes.
      // Aggregated away from `message`: it embeds the exception text, which changes
      // mid-outage and would restart the `for` clock.
      expr: `max by (job) ({__name__=~"(sonarr|radarr|lidarr)_system_health_issues", source="DownloadClientCheck"}) == 1`,
      for: "15m",
      priority: PRIORITY.NORMAL,
      annotations: {
        summary: "{{ $labels.job }} has been unable to reach a download client for 15 minutes",
      },
    },
    {
      alert: "ArrIndexersUnavailable",
      // Only the "nothing can search" states. IndexerStatusCheck at warning level
      // (some indexers backing off) is routine: 100+ episodes per app over 90 days,
      // most past 15 minutes. Its error level means every indexer is down.
      expr: `max by (job) (
        {__name__=~"(sonarr|radarr|lidarr)_system_health_issues", source=~"IndexerRssCheck|IndexerSearchCheck"}
        or {__name__=~"(sonarr|radarr|lidarr)_system_health_issues", source="IndexerStatusCheck", type="error"}
      ) == 1`,
      for: "30m",
      priority: PRIORITY.NORMAL,
      annotations: {
        summary: "{{ $labels.job }} has had no usable indexers for 30 minutes",
      },
    },
    {
      alert: "ArrNotificationsFailing",
      // A Discord/Helmarr/Plex connection is in failure backoff, so the *arr's own
      // notifications are silently going nowhere. Episodes under an hour are
      // usually the same WAN blips behind ArrDownloadClientUnavailable.
      expr: `max by (job) ({__name__=~"(sonarr|radarr|lidarr)_system_health_issues", source="NotificationStatusCheck"}) == 1`,
      for: "1h",
      priority: PRIORITY.LOW,
      annotations: {
        summary: "{{ $labels.job }} has had failing notification connections for an hour",
      },
    },
  ],
});

NewArgoApp("media", {
  sync_policy: {
    automated: {
      prune: true,
      selfHeal: true,
    },
  },
  namespace: namespace,
  source: ArgoAppSource.GENERATORS,
  recurse: true,
  autoUpdate: {
    // Derived from every image this app actually deploys, rather than from
    // `mediaApps` plus a hand-maintained tail. navidrome, kometa, qbittorrent
    // and checkrr are each constructed outside that array, and only navidrome
    // was ever restated here -- so kometa sat unwatched for as long as it has
    // existed.
    images: [
      NAVIDROME_IMAGE,
      KOMETA_IMAGE,
      QBITTORRENT_IMAGE,
      GLUETUN_IMAGE,
      CHECKRR_IMAGE,
      ...mediaApps.map((mediaApp) => mediaApp.image),
    ].map(function (image): ArgoUpdaterImageProps {
      return {
        image: image.split(":")[0],
        versionConstraint: image.split(":").at(1),
        strategy: "digest",
      };
    }),
  },
});

app.synth();

// after synth, all files are written out to disk
NewKustomize(app.outdir);
