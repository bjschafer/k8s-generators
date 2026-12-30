import { Chart, Size } from "cdk8s";
import {
  ConfigMap,
  Cpu,
  EnvValue,
  ImagePullPolicy,
  ISecret,
  Namespaces,
  NetworkPolicy,
  NetworkPolicyPort,
  NetworkPolicyTrafficDefault,
  Pods,
  Probe,
  Volume,
} from "cdk8s-plus-34";
import { Construct } from "constructs";
import { readFileSync } from "fs";
import { join } from "path";
import { AppPlus } from "../../lib/app-plus";
import { RELOADER_ENABLED } from "../../lib/consts";
import { namespace } from "./app";
import { FETCH_IMAGE, NOBODY, PSQL_IMAGE, SECURITY_CONTEXT } from "./collector";

const name = "energy-feed";
const port = 8080;

// A failed export keeps the last good file, so a collector run rebuilding the
// views underneath it costs nothing but a retry.
const EXPORT_LOOP = `
trap 'exit 0' TERM
while true; do
  if psql -qAt -v ON_ERROR_STOP=1 -f /scripts/export.sql -o /data/.energy.json.tmp; then
    mv /data/.energy.json.tmp /data/energy.json
    delay=3600
  else
    delay=60
  fi
  sleep "$delay" &
  wait $!
done
`;

/**
 * Usage history as a static JSON file, so that Hermes' gateway can read it
 * without database credentials or a way to choose the query. VictoriaMetrics
 * can't hold this: it keeps 90 days, and Alliant's history goes back years.
 */
export class EnergyFeed extends Chart {
  constructor(scope: Construct, id: string, dbPassword: ISecret) {
    super(scope, id);

    const scripts = new ConfigMap(this, "scripts", {
      metadata: { name: `${name}-scripts`, namespace: namespace },
      data: { "export.sql": readFileSync(join(__dirname, "export.sql"), "utf-8") },
    });
    const scriptVol = Volume.fromConfigMap(this, "scripts-vol", scripts);
    const dataVol = Volume.fromEmptyDir(this, "data-vol", "data", {
      sizeLimit: Size.mebibytes(32),
    });

    const feed = new AppPlus(this, "app", {
      name: name,
      namespace: namespace,
      image: FETCH_IMAGE,
      annotations: RELOADER_ENABLED,
      command: ["python3", "-m", "http.server", `${port}`, "--directory", "/data"],
      ports: [port],
      resources: {
        cpu: { request: Cpu.millis(10) },
        memory: { request: Size.mebibytes(32), limit: Size.mebibytes(128) },
      },
      extraVolumeMounts: [{ volume: dataVol, mountPath: "/data" }],
      securityContext: { ...SECURITY_CONTEXT, fsGroup: NOBODY },
      containerSecurityContext: SECURITY_CONTEXT,
      automountServiceAccount: false,
      // Ready once there is something to serve.
      readinessProbe: Probe.fromHttpGet("/energy.json", { port: port }),
      disableIngress: true,
    });

    const exporter = feed.Deployment.addContainer({
      name: "export",
      image: PSQL_IMAGE,
      imagePullPolicy: ImagePullPolicy.IF_NOT_PRESENT,
      securityContext: SECURITY_CONTEXT,
      command: ["sh", "-c", EXPORT_LOOP],
      envVariables: {
        // The read replica, which can't be written to whatever the role allows.
        PGHOST: EnvValue.fromValue("prod-ro.postgres.svc.cluster.local"),
        PGPORT: EnvValue.fromValue("5432"),
        PGDATABASE: EnvValue.fromValue("energy"),
        PGUSER: EnvValue.fromValue("energy"),
        PGPASSWORD: EnvValue.fromSecretValue({ secret: dbPassword, key: "password" }),
      },
      resources: {
        cpu: { request: Cpu.millis(10) },
        memory: { request: Size.mebibytes(32), limit: Size.mebibytes(128) },
      },
    });
    exporter.mount("/scripts", scriptVol);
    exporter.mount("/data", dataVol);

    // The file has no authentication, so only Hermes' gateway may fetch it.
    new NetworkPolicy(this, "netpol", {
      metadata: { name: name, namespace: namespace },
      selector: feed.Deployment,
      ingress: {
        default: NetworkPolicyTrafficDefault.DENY,
        rules: [
          {
            peer: Pods.select(this, "gateway-pods", {
              namespaces: Namespaces.select(this, "hermes-ns", {
                labels: { "kubernetes.io/metadata.name": "hermes" },
              }),
              labels: { "app.kubernetes.io/name": "gateway" },
            }),
            ports: [NetworkPolicyPort.tcp(port)],
          },
        ],
      },
    });
  }
}
