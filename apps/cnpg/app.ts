import { App, Chart, JsonPatch } from "cdk8s";
import { Construct } from "constructs";
import { join } from "path";
import { basename } from "../../lib/util";
import { ENABLE_SERVERSIDE_APPLY, NewArgoApp } from "../../lib/argo";
import { DEFAULT_APP_PROPS, HOMELAB_CRITICAL_PRIORITY_CLASS } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { AddCRDs } from "../../lib/util";
import {
  VmPodScrape,
  VmPodScrapeSpecPodMetricsEndpointsTargetPort,
} from "../../imports/operator.victoriametrics.com";

const name = basename(__dirname);
const namespace = "cnpg-system";
const app = new App(DEFAULT_APP_PROPS(name));

// ServerSideApply is not optional here: the vendored Cluster and Pooler CRDs
// are ~460KB and ~650KB, far past the 256KB ceiling on the
// last-applied-configuration annotation that a client-side apply would try to
// write.
NewArgoApp(name, {
  namespace: namespace,
  ...ENABLE_SERVERSIDE_APPLY,
});

/**
 * The CloudNativePG operator and its barman-cloud backup plugin.
 *
 * Deliberately a separate Argo app from `postgres`: this owns cluster-scoped
 * CRDs and lives in cnpg-system, while the databases it manages are namespaced
 * in `postgres` and have their own lifecycle. It is also the more dangerous of
 * the two -- the Cluster CRD vendored here is what every running database is an
 * instance of, so losing it loses them.
 */
class Cnpg extends Chart {
  constructor(scope: Construct, id: string) {
    // No chart-level namespace, deliberately unlike the other vendored-bundle
    // apps. cdk8s stamps it onto every object including cluster-scoped ones,
    // which for CNPG would mean Argo rewriting all ten CRDs -- including
    // `clusters.postgresql.cnpg.io`, the one every live database is an
    // instance of -- purely to add a field the API server ignores. Upstream's
    // bundle already qualifies every namespaced object, so omitting it makes
    // the cutover a true no-op.
    super(scope, id);

    // The bundle ships Namespace.cnpg-system.yaml and update-crds keeps
    // rewriting it, but NewKustomize filters `Namespace*` out of
    // kustomization.yaml, so it is never applied -- CreateNamespace=true owns
    // the namespace instead.
    //
    // That gap bit during the cutover. The old prod Application managed the
    // Namespace, so the identically-named new one inherited it as a tracked
    // resource, found it absent from its own desired state, and pruned it.
    // Everything in cnpg-system went with it, and termination then wedged on
    // the barman-cloud Service's cnpg.io/cleanupPlugin finalizer, which only
    // the operator -- by then deleted -- would have cleared. Clearing that
    // finalizer by hand let the namespace drain and Argo rebuild it.
    //
    // It is not a recurring risk: the rebuilt namespace is a CreateNamespace
    // prerequisite with no tracking metadata, so it is no longer prunable. The
    // databases were never in danger, living in `postgres` rather than here,
    // but a future prod->generators cutover of an app whose namespace holds
    // PVCs would not get off so lightly.
    //
    // Three upstream bundles, vendored by `mise run update-crds`:
    //   cnpg                  - operator CRDs, RBAC, webhooks, Deployment
    //   cnpg-barman-cloud     - the backup plugin behind the ObjectStores
    //   cnpg-image-catalogs   - ClusterImageCatalogs (refresh-on-request only,
    //                           see the note in tools/sources.ts)
    // All three land in crds/ and are deployed verbatim apart from the patch
    // below; see tools/sources.ts.
    const included = AddCRDs(this, join(__dirname, "crds"));

    // Two of each, on separate nodes. Upstream ships one, and a switchover
    // needs both: the operator repoints the -rw Service at the new primary, and
    // it refuses to reconcile a Cluster at all while the plugin is unreachable.
    // On 2026-12-25 kured drained a node holding a primary plus one of these,
    // twice, and what is normally a ~15s switchover took 80-95s each time.
    //
    // The standby operator waits on the leader lease; every barman-cloud
    // replica serves (since v0.16.0). barman-cloud stays on upstream's Recreate
    // strategy, so version bumps still blip it.
    //
    // Required, not preferred: sharing a node defeats the point, and there are
    // four workers.
    //
    // Same priority as the databases. Without it a Postgres instance looking
    // for a node preempts the operator that is managing its rollout, as prod-2
    // did the day this was added.
    for (const [deployment, labels] of Object.entries({
      "cnpg-controller-manager": { "app.kubernetes.io/name": "cloudnative-pg" },
      "barman-cloud": { app: "barman-cloud" },
    })) {
      const obj = included
        .flatMap((include) => include.apiObjects)
        .find((o) => o.kind === "Deployment" && o.name === deployment);
      if (!obj) {
        throw new Error(`Deployment ${deployment} not found in the vendored CNPG manifests`);
      }
      obj.addJsonPatch(
        JsonPatch.add("/spec/replicas", 2),
        JsonPatch.add("/spec/template/spec/priorityClassName", HOMELAB_CRITICAL_PRIORITY_CLASS),
        JsonPatch.add("/spec/template/spec/affinity", {
          podAntiAffinity: {
            requiredDuringSchedulingIgnoredDuringExecution: [
              { labelSelector: { matchLabels: labels }, topologyKey: "kubernetes.io/hostname" },
            ],
          },
        }),
      );
    }

    // Hand-written -- upstream ships no scrape config. The operator serves
    // metrics on the controller pods directly rather than behind a Service.
    new VmPodScrape(this, "podscrape", {
      metadata: {
        name: name,
        namespace: namespace,
        labels: {
          "app.kubernetes.io/instance": name,
        },
      },
      spec: {
        namespaceSelector: {
          matchNames: [namespace],
        },
        podMetricsEndpoints: [
          {
            targetPort: VmPodScrapeSpecPodMetricsEndpointsTargetPort.fromString("metrics"),
          },
        ],
        selector: {
          matchLabels: { "app.kubernetes.io/name": "cloudnative-pg" },
        },
      },
    });
  }
}

new Cnpg(app, name);

app.synth();

NewKustomize(app.outdir);
