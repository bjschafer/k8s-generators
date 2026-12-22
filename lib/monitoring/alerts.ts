import { Chart } from "cdk8s";
import { Construct } from "constructs";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { VmRule, VmRuleSpecGroupsRules } from "../../imports/operator.victoriametrics.com";
import { RULE_NAMESPACE } from "./victoriametrics";

/**
 * Where an alert goes. This is the only routing input: the Alertmanager route in
 * apps/metrics/vmresources.ts matches on it, so it's required on every rule.
 */
export enum PRIORITY {
  /**
   * Pushover, bypassing quiet hours. For shared infrastructure that takes everything
   * else down with it (nodes, etcd, Ceph, Postgres, power), not for a single app.
   */
  HIGH = "1",
  /** Pushover, held during quiet hours. */
  NORMAL = "0",
  /** Dashboard only: visible in Alertmanager and Grafana, never sent anywhere. */
  LOW = "-1",
}

/** Selects the rules the `logs` VMAlert evaluates (apps/logs/app.ts). */
export const LOGS_RULE = {
  "alerts.cmdcentral.xyz/kind": "logs",
};

/**
 * `runbook_url` for an alert whose runbook lives at docs/runbooks/<alert>.md. The Pushover
 * receiver opens it when the notification is tapped (apps/metrics/vmresources.ts). Throws at
 * synth time if the file is missing, so a rename can't leave a page linking to a 404.
 */
export function runbookUrl(alert: string): string {
  const file = `docs/runbooks/${alert}.md`;
  if (!existsSync(join(__dirname, "../..", file))) {
    throw new Error(`runbook for ${alert} not found at ${file}`);
  }
  return `https://github.com/bjschafer/k8s-generators/blob/main/${file}`;
}

export interface AlertRule extends Omit<
  VmRuleSpecGroupsRules,
  "alert" | "annotations" | "labels" | "record"
> {
  readonly alert: string;
  readonly priority: PRIORITY;
  readonly annotations: { readonly summary: string; readonly [key: string]: string };
}

export interface AlertProps {
  readonly name: string;
  readonly rules: AlertRule[];
  /** LogsQL rules, evaluated by the `logs` VMAlert instead of the `metrics` one. */
  readonly logs?: boolean;
}

export class Alert extends Chart {
  constructor(scope: Construct, id: string, props: AlertProps) {
    super(scope, id);

    const kind = props.logs ? "logs" : "metrics";

    // Rules deliberately carry no static `namespace` label: the alert keeps the
    // namespace of the series that fired it. Routing doesn't depend on it because
    // the VMAlertmanager sets disableNamespaceMatcher (apps/metrics/vmresources.ts).
    new VmRule(this, `${id}-rule`, {
      metadata: {
        name: props.name,
        namespace: RULE_NAMESPACE[kind],
        labels: {
          "alerts.cmdcentral.xyz/kind": kind,
        },
      },
      spec: {
        groups: [
          {
            name: props.name,
            type: props.logs ? "vlogs" : undefined,
            rules: props.rules.map(({ priority, ...rule }) => ({ ...rule, labels: { priority } })),
          },
        ],
      },
    });
  }
}
