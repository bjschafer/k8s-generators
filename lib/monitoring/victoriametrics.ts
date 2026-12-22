import { Chart } from "cdk8s";
import {
  VmPodScrape,
  VmRule,
  VmRuleSpecGroups,
  VmRuleSpecGroupsRules,
  VmServiceScrape,
  VmServiceScrapeSpec,
} from "../../imports/operator.victoriametrics.com";
import { Construct } from "constructs";

export interface CmdcentralServiceMonitorProps {
  name: string;
  namespace: string;
  matchLabels: { [key: string]: string };
  portName?: string;
  extraConfig?: Partial<VmServiceScrapeSpec>;
}

export class CmdcentralServiceMonitor extends Chart {
  constructor(scope: Construct, id: string, props: CmdcentralServiceMonitorProps) {
    super(scope, id);

    new VmServiceScrape(this, "servicemonitor", {
      metadata: {
        name: props.name,
        namespace: props.namespace,
      },
      spec: {
        namespaceSelector: {
          matchNames: [props.namespace],
        },
        endpoints: [{ port: props.portName ?? "metrics" }],
        selector: {
          matchLabels: props.matchLabels,
        },
        ...props.extraConfig,
      },
    });
  }
}

export interface CmdcentralPodMonitorProps {
  name: string;
  namespace: string;
  matchLabels: { [key: string]: string };
  /** Port name on the pod (matches the named container port) */
  portName: string;
}

export class CmdcentralPodMonitor extends Chart {
  constructor(scope: Construct, id: string, props: CmdcentralPodMonitorProps) {
    super(scope, id);

    new VmPodScrape(this, "podmonitor", {
      metadata: {
        name: props.name,
        namespace: props.namespace,
      },
      spec: {
        namespaceSelector: {
          matchNames: [props.namespace],
        },
        podMetricsEndpoints: [{ port: props.portName }],
        selector: {
          matchLabels: props.matchLabels,
        },
      },
    });
  }
}

export interface RecordingRule extends Omit<VmRuleSpecGroupsRules, "alert" | "record"> {
  readonly record: string;
}

export interface MonitoringRuleProps {
  name: string;
  /** Recording rules only. Alerts go through `Alert` (./alerts), which makes them name a route. */
  ruleGroups: (Omit<VmRuleSpecGroups, "rules"> & { rules: RecordingRule[] })[];
  /**
   * Extra labels for the VMRule. Merged on top of the defaults, winning on key
   * collision.
   */
  labels?: { [key: string]: string };
}

/**
 * Namespace that a VMRule must live in to be evaluated, by the VMAlert that reads it.
 *
 * Both VMAlerts set `ruleSelector` but leave `ruleNamespaceSelector` nil. In the
 * VM operator's selector logic `selectAllByDefault: true` only means "all
 * namespaces" when *both* selectors are nil -- once `ruleSelector` is set, the
 * nil namespace selector falls back to its default meaning of "the VMAlert's own
 * namespace". A VMRule anywhere else is never evaluated, and nothing says so: the
 * media alerts sat in `media` from 2026-10-10 to 2026-12-21 with an `operational`
 * status and a Synced/Healthy app, and never ran once.
 */
export const RULE_NAMESPACE = { metrics: "metrics", logs: "logs" } as const;

export class MonitoringRule extends Chart {
  constructor(scope: Construct, id: string, props: MonitoringRuleProps) {
    super(scope, id);

    new VmRule(this, "rule", {
      metadata: {
        name: props.name,
        namespace: RULE_NAMESPACE.metrics,
        labels: {
          // Matches the `metrics` VMAlert's ruleSelector.
          "alerts.cmdcentral.xyz/kind": "metrics",
          ...props.labels,
        },
      },
      spec: {
        groups: props.ruleGroups,
      },
    });
  }
}
