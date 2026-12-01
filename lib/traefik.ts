import { Chart } from "cdk8s";
import { Construct } from "constructs";
import {
  IngressRoute,
  IngressRouteSpecRoutesKind,
  IngressRouteSpecRoutesServicesKind,
  IngressRouteSpecRoutesServicesPort,
} from "../imports/traefik.io";
import { IntOrString } from "../imports/k8s";
import { Certificate } from "../imports/cert-manager.io";
import { CLUSTER_ISSUER, externalDnsTarget } from "./consts";

export interface AuthentikIngressRouteProps {
  namespace: string;
  hostname: string;
  upstreamService: {
    name: string;
    port: IntOrString;
  };
  tlsSecretName: string;
  createCertificate: boolean;
}

/**
 * An IngressRoute gated by forward-auth through authentik's embedded outpost.
 *
 * The host also needs an `authentik_provider_proxy` (mode `forward_single`)
 * attached to the embedded outpost in tf-authentik, or every request is
 * refused. Mirrors the routes navidrome (apps/media/navidrome.ts) hand-rolls.
 */
export class AuthentikIngressRoute extends Chart {
  constructor(scope: Construct, name: string, props: AuthentikIngressRouteProps) {
    super(scope, `${name}-authentik-ingressroute`);

    if (props.createCertificate) {
      new Certificate(this, `${name}-certificate`, {
        metadata: {
          name: name,
          namespace: props.namespace,
        },
        spec: {
          dnsNames: [props.hostname],
          issuerRef: CLUSTER_ISSUER,
          secretName: props.tlsSecretName,
        },
      });
    }

    new IngressRoute(this, `${name}-ingressroute`, {
      metadata: {
        name: name,
        namespace: props.namespace,
        // external-dns's traefik-proxy source has no status to read an
        // address from, so it needs the ingress LoadBalancer IP spelled out.
        annotations: externalDnsTarget("10.0.10.80"),
      },
      spec: {
        routes: [
          {
            kind: IngressRouteSpecRoutesKind.RULE,
            match: `Host(\`${props.hostname}\`)`,
            middlewares: [
              {
                // created by the outpost itself; see its config in tf-authentik
                name: "ak-outpost-authentik-embedded-outpost",
                namespace: "authentik",
              },
            ],
            priority: 10,
            services: [
              {
                name: props.upstreamService.name,
                kind: IngressRouteSpecRoutesServicesKind.SERVICE,
                port: props.upstreamService.port,
              },
            ],
          },
          {
            kind: IngressRouteSpecRoutesKind.RULE,
            match: `Host(\`${props.hostname}\`) && PathPrefix(\`/outpost.goauthentik.io/\`)`,
            priority: 15,
            services: [
              {
                kind: IngressRouteSpecRoutesServicesKind.SERVICE,
                name: "ak-outpost-authentik-embedded-outpost",
                namespace: "authentik",
                port: IngressRouteSpecRoutesServicesPort.fromNumber(9000),
              },
            ],
          },
        ],
        tls: {
          secretName: props.tlsSecretName,
        },
      },
    });
  }
}
