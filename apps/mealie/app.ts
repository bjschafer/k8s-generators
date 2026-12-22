import { App, Duration, Size } from "cdk8s";
import { Cpu, EnvFrom, EnvValue, Probe } from "cdk8s-plus-34";
import { basename } from "path";
import { Middleware } from "../../imports/traefik.io";
import { AppPlus } from "../../lib/app-plus";
import { NewArgoApp } from "../../lib/argo";
import { BRAND, FRAPPE, LATTE } from "../../lib/branding";
import { DEFAULT_APP_PROPS, NONROOT_SECURITY_CONTEXT_UID, TZ } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { WellKnownLabels } from "../../lib/labels";
import { OpenBaoSecret } from "../../lib/secrets";

const namespace = basename(__dirname);
const name = namespace;
const app = new App(DEFAULT_APP_PROPS(namespace));

// The major line the updater is allowed to follow. Nothing else in the repo
// would mention a v4, so Renovate watches this const for it.
// renovate: datasource=docker depName=ghcr.io/mealie-recipes/mealie
const majorVersion = "v3";
const port = 9000;
// The canonical host. Mealie takes one BASE_URL and always sends the SSO callback
// there, but keeps the login state in a cookie on whichever host the login
// started from, so a login begun on any other host fails with mismatching_state.
const domain = "mealie.cmdcentral.xyz";
// Redirected to `domain` below rather than served.
const aliasDomain = "recipes.cmdcentral.xyz";

NewArgoApp(name, {
  namespace: namespace,
  autoUpdate: {
    images: [
      {
        image: "ghcr.io/mealie-recipes/mealie",
        strategy: "semver",
        versionConstraint: `${majorVersion}.x.x`,
      },
    ],
  },
});

const dbCreds = new OpenBaoSecret(app, "db-creds", {
  name: "db-creds",
  namespace: namespace,
  keys: ["POSTGRES_PASSWORD"],
});

const oidcCreds = new OpenBaoSecret(app, "oidc-creds", {
  name: "oidc-creds",
  namespace: namespace,
  refs: {
    OIDC_CLIENT_SECRET: { path: `${namespace}/authentik`, property: "client_secret" },
  },
});

const aiSecrets = new OpenBaoSecret(app, "ai-secrets", {
  name: "ai",
  namespace: namespace,
  keys: ["OPENAI_BASE_URL", "OPENAI_API_KEY"],
});

const mealie = new AppPlus(app, `${name}-app`, {
  name: name,
  namespace: namespace,
  image: "ghcr.io/mealie-recipes/mealie",
  labels: {
    [WellKnownLabels.Name]: name,
  },
  resources: {
    cpu: {
      request: Cpu.millis(100),
      limit: Cpu.millis(1000),
    },
    memory: {
      request: Size.mebibytes(512),
      limit: Size.mebibytes(1024),
    },
  },
  ports: [port],
  // run.sh chowns /app and gosus to 911 when started as root, and does nothing
  // when it already is 911. Only /app/data is written at runtime, and it's
  // 911-owned.
  securityContext: NONROOT_SECURITY_CONTEXT_UID(911, 911),
  containerSecurityContext: NONROOT_SECURITY_CONTEXT_UID(911, 911),
  livenessProbe: Probe.fromTcpSocket({
    port: port,
    initialDelaySeconds: Duration.seconds(45),
    periodSeconds: Duration.seconds(20),
    failureThreshold: 3,
  }),
  readinessProbe: Probe.fromTcpSocket({
    port: port,
    initialDelaySeconds: Duration.seconds(45),
    periodSeconds: Duration.seconds(20),
    failureThreshold: 3,
  }),
  extraIngressHosts: [aliasDomain],
  extraEnv: {
    // shared-config
    API_URL: EnvValue.fromValue("http://mealie-api:9000"),
    API_PORT: EnvValue.fromValue("9000"),
    BASE_URL: EnvValue.fromValue(`https://${domain}`),
    TZ: EnvValue.fromValue(TZ),

    // db-config
    DB_ENGINE: EnvValue.fromValue("postgres"),
    POSTGRES_USER: EnvValue.fromValue("mealie"),
    POSTGRES_SERVER: EnvValue.fromValue("prod.postgres.svc.cluster.local"),
    POSTGRES_PORT: EnvValue.fromValue("5432"),
    POSTGRES_DB: EnvValue.fromValue("mealie"),

    // oidc config
    OIDC_AUTH_ENABLED: EnvValue.fromValue("true"),
    OIDC_SIGNUP_ENABLED: EnvValue.fromValue("true"),
    OIDC_CONFIGURATION_URL: EnvValue.fromValue(
      "https://login.cmdcentral.xyz/application/o/recipes/.well-known/openid-configuration",
    ),
    OIDC_CLIENT_ID: EnvValue.fromValue("rjTPdiqrJJrjrFYasLpcZG9gNfU0xoaqLdNZJXX9"),
    OIDC_AUTO_REDIRECT: EnvValue.fromValue("true"),
    OIDC_REMEMBER_ME: EnvValue.fromValue("true"),
    OIDC_ADMIN_GROUP: EnvValue.fromValue("wheel"),
    OIDC_USER_GROUP: EnvValue.fromValue("Mealie users"),
    OIDC_PROVIDER_NAME: EnvValue.fromValue(BRAND.name),
    // Catppuccin to match the rest of cmdcentral: Frappé in dark mode, Latte
    // in light (mealie lets each user pick)
    ...Object.fromEntries(
      (["LIGHT", "DARK"] as const).flatMap((mode) => {
        const c = mode === "DARK" ? FRAPPE : LATTE;
        return Object.entries({
          PRIMARY: c.mauve,
          ACCENT: c.blue,
          SECONDARY: c.pink,
          SUCCESS: c.green,
          INFO: c.sapphire,
          WARNING: c.peach,
          ERROR: c.red,
        }).map(([key, colour]) => [`THEME_${mode}_${key}`, EnvValue.fromValue(colour)]);
      }),
    ),

    // ai config
    OPENAI_MODEL: EnvValue.fromValue("@cf/meta/llama-4-scout-17b-16e-instruct"),
    ...aiSecrets.toEnvValues(),
  },
  envFrom: [
    new EnvFrom(undefined, undefined, dbCreds.secret),
    new EnvFrom(undefined, undefined, oidcCreds.secret),
  ],
  volumes: [
    {
      name: "config",
      mountPath: "/app/data/",
      props: {
        storage: Size.gibibytes(2),
      },
    },
  ],
});

// Temporary, so browsers don't cache it if the canonical host ever changes.
// Base cdk8s: Middleware is a traefik CRD with no cdk8s-plus equivalent.
const canonicalHost = new Middleware(mealie, `${name}-canonical-host`, {
  metadata: {
    name: `${name}-canonical-host`,
    namespace: namespace,
  },
  spec: {
    redirectRegex: {
      regex: `^https?://${aliasDomain.replaceAll(".", "\\.")}/(.*)`,
      replacement: `https://${domain}/$\{1}`,
      permanent: false,
    },
  },
});
mealie.Ingress?.metadata.addAnnotation(
  "traefik.ingress.kubernetes.io/router.middlewares",
  `${namespace}-${canonicalHost.name}@kubernetescrd`,
);

app.synth();
NewKustomize(app.outdir);
