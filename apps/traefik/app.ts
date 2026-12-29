import { App, Chart, Include } from "cdk8s";
import { Construct } from "constructs";
import { join } from "path";
import { basename } from "../../lib/util";
import { HelmChartConfig, HelmChartConfigSpecFailurePolicy } from "../../imports/helm.cattle.io";
import {
  IngressRoute,
  IngressRouteSpecRoutesKind,
  IngressRouteSpecRoutesServicesKind,
  Middleware,
} from "../../imports/traefik.io";
import { NewArgoApp } from "../../lib/argo";
import { DEFAULT_APP_PROPS } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";

const name = basename(__dirname);
// k3s ships traefik as a bundled addon and its helm-controller only looks for
// a HelmChartConfig named after the chart, in the namespace the chart is
// deployed to. Neither the name nor the namespace is ours to choose.
const namespace = "kube-system";
const app = new App(DEFAULT_APP_PROPS(name));

NewArgoApp(name, {
  namespace: namespace,
});

/**
 * Configuration overrides for the addons k3s installs itself.
 *
 * This app deploys no traefik. k3s renders the chart from its own packaged
 * HelmChart resource; a HelmChartConfig is the only supported way to feed
 * values into it, and helm-controller re-runs the release whenever the values
 * change. So the traefik object here is the entire ingress configuration for
 * the cluster, and editing it redeploys traefik.
 *
 * It lived in the prod repo but no Argo app ever pointed at that directory, so
 * for the last three years it was only whatever someone last ran `kubectl
 * apply` on -- the live object still carried a last-applied-configuration
 * annotation to prove it. Bringing it under GitOps is the point of this app.
 */
class Traefik extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id);

    // Included verbatim rather than rebuilt from a values object on purpose.
    // helm-controller keys off `valuesContent`, which is one opaque YAML
    // string; re-serializing it from TypeScript would almost certainly emit a
    // different-but-equivalent string, and that alone is enough to trigger a
    // helm upgrade of the ingress every pod in the cluster sits behind.
    // Verified byte-identical to the live object before it was vendored.
    new Include(this, "helmchartconfig", {
      url: join(__dirname, "manifests", "HelmChartConfig.traefik.yaml"),
    });

    // k3s v1.37.3's bundled gateway-api-crd HelmChart sets both takeOwnership
    // (which forces client-side apply) and forceConflicts (which needs
    // server-side apply). Helm rejects the pair, the klipper-helm script exits
    // 0 anyway, and helm-controller replaces the Job every ~20s forever: each
    // pass writes a ~0.9MB failed release Secret, which lit up
    // KubernetesApiClientErrors (404/422 PATCHes on the replaced Job),
    // EtcdHighCommitDurations, and reloader CPU throttling from re-hashing
    // every Secret write. Started with the 1.37.2 -> 1.37.3 upgrade on
    // 2026-12-04. https://github.com/k3s-io/k3s/issues/15097
    //
    // Base CDK8S (imported CRD) since cdk8s-plus has no helm.cattle.io types.
    // failurePolicy must stay explicit: the HelmChartConfig CRD defaults it to
    // `reinstall`, which would override the HelmChart's `retry`, and a
    // reinstall of this chart deletes the Gateway API CRDs and every
    // Gateway/HTTPRoute with them.
    //
    // Delete this once k3s ships k3s-io/klipper-helm#151.
    new HelmChartConfig(this, "gateway-api-crd", {
      metadata: {
        name: "gateway-api-crd",
        namespace: namespace,
      },
      spec: {
        forceConflicts: false,
        failurePolicy: HelmChartConfigSpecFailurePolicy.RETRY,
      },
    });
  }
}

/**
 * Refuse the DMZ everything behind Traefik except the few paths it needs.
 *
 * The gateway lets the DMZ reach 10.0.10.80:443, and every app shares that
 * address, so a firewall rule can't tell them apart. Several have no login.
 * What stays reachable, for plex (10.0.4.12) and jellyfin (10.0.4.15):
 *
 * - logs, insert only: Vector ships there (roles/vector in the ansible repo).
 *   Queries need no login, so the rest of that host would expose every log.
 * - watchstate, for both media servers.
 * - login, for jellyfin's authentik sign-in.
 *
 * This works because externalTrafficPolicy Local gives Traefik the real client
 * address. Requests that aren't refused here fall through to the app's own
 * route.
 */
class DmzLimit extends Chart {
  constructor(scope: Construct, id: string) {
    super(scope, id);

    // Base cdk8s: Middleware and IngressRoute are traefik CRDs with no
    // cdk8s-plus equivalent.
    const denyAll = new Middleware(this, "deny-all", {
      metadata: {
        name: "deny-all",
        namespace: namespace,
      },
      // Traefik has no plain "deny"; no client's address is loopback.
      spec: { ipAllowList: { sourceRange: ["127.0.0.1/32"] } },
    });

    new IngressRoute(this, "ingressroute", {
      metadata: {
        name: "dmz-limit",
        namespace: namespace,
      },
      spec: {
        entryPoints: ["websecure"],
        routes: [
          {
            kind: IngressRouteSpecRoutesKind.RULE,
            // HostRegexp, never Host: external-dns takes the names out of any
            // Host() here, and would try to manage their DNS records from this
            // route as well as from the apps' own.
            match: [
              "ClientIP(`10.0.4.0/24`)",
              "!(HostRegexp(`^logs\\.cmdcentral\\.xyz$`) && PathPrefix(`/insert/elasticsearch`))",
              "!HostRegexp(`^(login|watchstate)\\.cmdcentral\\.xyz$`)",
            ].join(" && "),
            // Above every app's route; those default to the rule's length.
            priority: 100000,
            middlewares: [{ name: denyAll.name, namespace: namespace }],
            services: [
              {
                kind: IngressRouteSpecRoutesServicesKind.TRAEFIK_SERVICE,
                name: "noop@internal",
              },
            ],
          },
        ],
        tls: {},
      },
    });
  }
}

new Traefik(app, name);
new DmzLimit(app, "dmz-limit");

app.synth();

NewKustomize(app.outdir);
