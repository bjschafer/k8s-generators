import { Chart } from "cdk8s";
import { Construct } from "constructs";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { VmRule, VmRuleSpecGroupsRules } from "../../imports/operator.victoriametrics.com";

export const SEND_TO_PUSHOVER = {
  push_notify: "true",
};

export enum PRIORITY {
  /** Bypass quiet hours */
  HIGH = "1",
  /** Normal priority */
  NORMAL = "0",
  /** No sound */
  LOW = "-1",
}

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

export interface AlertProps {
  name: string;
  namespace: string;
  rules: VmRuleSpecGroupsRules[];
  logs?: boolean;
}

export class Alert extends Chart {
  constructor(scope: Construct, id: string, props: AlertProps) {
    super(scope, id);

    // Rules deliberately carry no static `namespace` label: the alert keeps the
    // namespace of the series that fired it. Routing doesn't depend on it because
    // the VMAlertmanager sets disableNamespaceMatcher (apps/metrics/vmresources.ts).
    new VmRule(this, `${id}-rule`, {
      metadata: {
        name: props.name,
        namespace: props.namespace,
        labels: {
          "alerts.cmdcentral.xyz/kind": props.logs ? "logs" : "metrics",
        },
      },
      spec: {
        groups: [
          {
            name: props.name,
            type: props.logs ? "vlogs" : undefined,
            rules: props.rules,
          },
        ],
      },
    });
  }
}
