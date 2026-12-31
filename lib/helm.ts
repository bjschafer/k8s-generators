import { Chart, Helm, HelmProps } from "cdk8s";
import { Construct } from "constructs";
import { cachedChart, type ChartRef } from "./charts";
import { KUBERNETES_VERSION } from "./consts";

// Set by mise from the pinned kubectl version; see mise.toml [env]. Checked
// lazily here (rather than at module load in lib/consts.ts) so importing
// consts.ts doesn't break tooling that never renders a Helm chart.
//
// Also enforces that the kubectl pin matches K3S_VERSION. Renovate bumps both in
// one PR, but a hand edit to either could otherwise render every chart's
// .Capabilities against a Kubernetes version the cluster isn't running.
function getKubeVersion(): string {
  const kubeVersion = process.env.KUBE_VERSION;
  if (!kubeVersion) throw new Error("KUBE_VERSION is not set — run via mise");
  if (kubeVersion !== KUBERNETES_VERSION) {
    throw new Error(
      `mise.toml kubectl pin (${kubeVersion}) does not match K3S_VERSION in lib/consts.ts (${KUBERNETES_VERSION}) — bump them together`,
    );
  }
  return kubeVersion;
}

interface values {
  [key: string]: any;
}

/** cdk8s's Helm, rendering from the local chart cache instead of the network. */
export class CachedHelm extends Helm {
  constructor(scope: Construct, id: string, props: HelmProps & ChartRef) {
    const { chart, repo, version, ...rest } = props;
    super(scope, id, { ...rest, chart: cachedChart({ chart, repo, version }) });
  }
}

export interface HelmAppProps<T extends values> extends Omit<HelmProps, "values"> {
  readonly chart: string;
  readonly repo: string;
  readonly version: string;
  readonly values: T;
}

export class HelmApp<T extends values> extends Chart {
  constructor(scope: Construct, id: string, props: HelmAppProps<T>) {
    super(scope, id);

    new CachedHelm(this, `${id}-chart`, {
      ...props,
      helmFlags: [...(props.helmFlags ?? []), "--kube-version", getKubeVersion()],
    });
  }
}
