import { Construct } from "constructs";
import { Chart, Duration, Size } from "cdk8s";
import {
  ContainerResources,
  Cpu,
  Deployment,
  DeploymentStrategy,
  EnvValue,
  ImagePullPolicy,
  Ingress,
  IngressBackend,
  ISecret,
  MountOptions,
  PersistentVolumeAccessMode,
  PersistentVolumeClaim,
  PersistentVolumeMode,
  Probe,
  ResourceFieldPaths,
  Secret,
  ServicePort,
  Volume,
} from "cdk8s-plus-34";
import { StorageClass } from "./volume";
import {
  DEFAULT_SECURITY_CONTEXT,
  GET_SERVICE_URL,
  LSIO_ENVVALUE,
  NONROOT_SECURITY_CONTEXT_UID,
  RUNTIME_DEFAULT_SECCOMP,
} from "./consts";
import { NFSConcreteVolume } from "./nfs";
import { VmServiceScrape } from "../imports/operator.victoriametrics.com";

// renovate: datasource=docker depName=ghcr.io/onedr0p/exportarr
const exportarrVersion = "v2.3.0";
const exportarrPort = 9707;
const mediaLabel = { "app.kubernetes.io/instance": "media" };

// Shape shared by the pod- and container-level security contexts. Pod ignores
// readOnlyRootFilesystem and container ignores fsGroup; both are passed the
// same object, as cdk8s-plus only type-checks excess properties on literals.
export interface MediaAppSecurityContext {
  readonly ensureNonRoot?: boolean;
  readonly readOnlyRootFilesystem?: boolean;
  readonly user?: number;
  readonly group?: number;
  readonly fsGroup?: number;
}

export interface MediaAppProps {
  readonly name: string;
  readonly namespace: string;
  readonly port: number;
  readonly image: string;
  readonly resources: ContainerResources;
  // Defaults to DEFAULT_SECURITY_CONTEXT. Override for images that aren't the
  // usual linuxserver.io ones -- e.g. distroless images that must be pinned to
  // MEDIA_UID so they can write to the NFS exports the rest of the stack owns.
  readonly securityContext?: MediaAppSecurityContext;
  // Set false for apps whose own config env vars share a prefix with their
  // service name -- kubelet injects legacy Docker-link vars (<SVCNAME>_PORT,
  // <SVCNAME>_SERVICE_HOST, ...) for every service in the namespace, and those
  // silently clobber same-named app config. Left undefined elsewhere so the
  // existing apps keep the kubelet default (true) and don't churn a rollout.
  readonly enableServiceLinks?: boolean;
  readonly extraHostnames?: string[];
  readonly extraEnv?: { [key: string]: EnvValue };
  readonly nfsMounts?: {
    mountPoint: string;
    nfsConcreteVolume: NFSConcreteVolume;
    mountOptions?: MountOptions;
  }[];
  readonly configVolume?: {
    size?: Size;
    mountPath?: string;
  };
  // Scratch space mounted over a path the image ships. Chiefly a way to keep a
  // slow-booting image from paying an overlayfs copy-up: an entrypoint that
  // chowns a big baked-in cache tree has to copy every file out of the image
  // layer first, and masking that path with an emptyDir makes the walk trivial.
  readonly emptyDirMounts?: {
    mountPoint: string;
    sizeLimit?: Size;
  }[];
  // Probe timing for the app container. The *arr apps are Go/.NET binaries that
  // bind their port almost immediately, so the defaults (probe from t=0, die
  // after 3 failures) suit them; anything slower to boot -- a Rails app running
  // migrations, say -- needs an explicit grace period or the liveness probe
  // kills it before it ever listens. `initialDelay` deliberately applies to
  // liveness only: a readiness probe failing while the app boots costs nothing
  // but a few seconds of endpoint registration, whereas delaying it just delays
  // the app going live.
  readonly probeOptions?: {
    initialDelay?: Duration;
    period?: Duration;
    failureThreshold?: number;
  };
  readonly monitoringConfig?: {
    enableExportarr: boolean;
    enableServiceMonitor: boolean;
    existingApiSecretName?: string;
  };
  readonly ingressSecret: ISecret;
  // Traefik middleware for the ingress, as `<namespace>-<name>@kubernetescrd`.
  readonly ingressMiddleware?: string;
}

export class MediaApp extends Chart {
  constructor(scope: Construct, props: MediaAppProps) {
    super(scope, props.name);

    const configPVCName = `${props.name}`;

    let configVol: Volume | undefined;
    if (props.configVolume) {
      const pvc = new PersistentVolumeClaim(this, configPVCName, {
        metadata: {
          name: configPVCName,
          namespace: props.namespace,
          labels: {
            ...mediaLabel,
          },
        },
        accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
        storage: props.configVolume.size ?? Size.gibibytes(5),
        storageClassName: StorageClass.CEPH_RBD,
        volumeMode: PersistentVolumeMode.FILE_SYSTEM,
      });
      configVol = Volume.fromPersistentVolumeClaim(this, `${props.name}-vol`, pvc);
    }

    const securityContext = props.securityContext ?? DEFAULT_SECURITY_CONTEXT;

    const deploy = new Deployment(this, `${props.name}-deployment`, {
      metadata: {
        name: props.name,
        namespace: props.namespace,
        labels: {
          ...mediaLabel,
        },
      },
      replicas: 1,
      strategy: DeploymentStrategy.recreate(),
      securityContext: securityContext,
      enableServiceLinks: props.enableServiceLinks,
      containers: [
        {
          name: props.name,
          // an override that doesn't name a seccomp profile still gets RuntimeDefault
          securityContext: { seccompProfile: RUNTIME_DEFAULT_SECCOMP, ...securityContext },
          image: props.image,
          imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
          ports: [
            {
              name: "http",
              number: props.port,
            },
          ],
          resources: props.resources,
          envVariables: {
            ...LSIO_ENVVALUE,
            ...props.extraEnv,
          },
          readiness: Probe.fromTcpSocket({
            port: props.port,
            periodSeconds: props.probeOptions?.period,
            failureThreshold: props.probeOptions?.failureThreshold,
          }),
          liveness: Probe.fromTcpSocket({
            port: props.port,
            initialDelaySeconds: props.probeOptions?.initialDelay,
            periodSeconds: props.probeOptions?.period,
            failureThreshold: props.probeOptions?.failureThreshold,
          }),
        },
      ],
    });

    if (props.configVolume) {
      deploy.addVolume(configVol!);
      deploy.containers[0].mount(props.configVolume.mountPath ?? "/config", configVol!);
    }

    for (const emptyDirMount of props.emptyDirMounts ?? []) {
      const id = `${props.name}${emptyDirMount.mountPoint.replaceAll("/", "-")}`;
      const vol = Volume.fromEmptyDir(this, id, id, {
        sizeLimit: emptyDirMount.sizeLimit,
      });
      deploy.addVolume(vol);
      deploy.containers[0].mount(emptyDirMount.mountPoint, vol);
    }

    const existingVolumes = new Map<string, Volume>();

    for (const nfsMount of props.nfsMounts ?? []) {
      // we need to handle the edge case where the same volume is mounted at multiple (sub)paths.
      const existingVol = existingVolumes.get(nfsMount.nfsConcreteVolume.volume.name);
      let vol: Volume;
      if (!existingVol) {
        vol = Volume.fromPersistentVolumeClaim(
          this,
          nfsMount.nfsConcreteVolume.volume.name,
          nfsMount.nfsConcreteVolume.pvc,
        );
        existingVolumes.set(nfsMount.nfsConcreteVolume.volume.name, vol);
        deploy.addVolume(vol);
      } else {
        vol = existingVol;
      }

      deploy.containers[0].mount(nfsMount.mountPoint, vol, nfsMount.mountOptions);
    }

    const labels = deploy.matchLabels;
    if (props.monitoringConfig?.enableExportarr) {
      let apiKey: { [name: string]: EnvValue } = {};
      if (props.monitoringConfig.existingApiSecretName) {
        const secret = Secret.fromSecretName(
          this,
          props.monitoringConfig!.existingApiSecretName!,
          props.monitoringConfig!.existingApiSecretName!,
        );
        apiKey = {
          APIKEY: EnvValue.fromSecretValue({ secret: secret, key: "APIKEY" }),
        };
      }
      deploy.addContainer({
        // exportarr ships USER=nonroot, which the kubelet can't resolve for
        // runAsNonRoot; it's distroless nonroot, uid/gid 65532 per the image's
        // /etc/passwd.
        securityContext: NONROOT_SECURITY_CONTEXT_UID(65532, 65532),
        image: `ghcr.io/onedr0p/exportarr:${exportarrVersion}`,
        imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
        name: "exportarr",
        args: [props.name],
        portNumber: 9707,
        envVariables: {
          GOMAXPROCS: EnvValue.fromResource(ResourceFieldPaths.CPU_LIMIT),
          GOMEMLIMIT: EnvValue.fromResource(ResourceFieldPaths.MEMORY_LIMIT),
          PORT: EnvValue.fromValue(`${exportarrPort}`),
          URL: EnvValue.fromValue(GET_SERVICE_URL(props.name, props.namespace, true, props.port)),
          ...apiKey,
        },
        resources: {
          cpu: {
            request: Cpu.millis(100),
            limit: Cpu.millis(2000),
          },
          memory: {
            request: Size.mebibytes(128),
            limit: Size.mebibytes(384),
          },
        },
        readiness: Probe.fromHttpGet("/healthz", {
          port: 9707,
        }),
        liveness: Probe.fromHttpGet("/healthz", {
          port: 9707,
        }),
      });
    }

    if (props.monitoringConfig?.enableServiceMonitor) {
      new VmServiceScrape(this, `${props.name}-servicescrape`, {
        metadata: {
          name: props.name,
          namespace: props.namespace,
          labels: {
            ...mediaLabel,
          },
        },
        spec: {
          selector: {
            matchLabels: labels,
          },
          endpoints: [
            {
              port: props.monitoringConfig.enableExportarr ? "metrics" : "http",
              path: "/metrics",
            },
          ],
        },
      });
    }

    const portsToExpose: ServicePort[] = [
      { name: "http", targetPort: props.port, port: props.port },
    ];

    if (props.monitoringConfig?.enableExportarr) {
      portsToExpose.push({
        name: "metrics",
        targetPort: exportarrPort,
        port: exportarrPort,
      });
    }

    const svc = deploy.exposeViaService({
      name: props.name,
      ports: portsToExpose,
    });
    svc.metadata.addLabel("app.kubernetes.io/instance", "media");
    for (const key of Object.keys(labels)) {
      // HACK: this sucks, records are awful.
      svc.metadata.addLabel(key, labels[key]);
    }

    const ingress = new Ingress(this, `${props.name}-ingress`, {
      metadata: {
        name: props.name,
        namespace: props.namespace,
        labels: {
          ...mediaLabel,
        },
      },
    });
    ingress.addHostRule(
      `${props.name}.cmdcentral.xyz`,
      "/",
      IngressBackend.fromService(svc, { port: props.port }),
    );
    for (const hostname of props.extraHostnames ?? []) {
      ingress.addHostRule(hostname, "/", IngressBackend.fromService(svc, { port: props.port }));
    }
    if (props.ingressMiddleware) {
      ingress.metadata.addAnnotation(
        "traefik.ingress.kubernetes.io/router.middlewares",
        props.ingressMiddleware,
      );
    }
    ingress.addTls([{ hosts: [`${props.name}.cmdcentral.xyz`], secret: props.ingressSecret }]);
  }
}
