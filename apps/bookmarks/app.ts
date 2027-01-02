import { App, Duration, Size } from "cdk8s";
import { Cpu, EnvValue, PersistentVolumeAccessMode, Probe } from "cdk8s-plus-34";
import heredoc from "tsheredoc";
import { AppPlus } from "../../lib/app-plus";
import { ArgoAppSource, NewArgoApp } from "../../lib/argo";
import { BRAND } from "../../lib/branding";
import { DEFAULT_APP_PROPS } from "../../lib/consts";
import { NewKustomize } from "../../lib/kustomize";
import { basename } from "../../lib/util";
import { StorageClass } from "../../lib/volume";
import { OpenBaoSecret } from "../../lib/secrets";

const namespace = basename(__dirname);
const name = namespace;
const image = "ghcr.io/linkwarden/linkwarden";
const port = 3000;
const app = new App(DEFAULT_APP_PROPS(namespace));

NewArgoApp(name, {
  sync_policy: {
    automated: {
      prune: true,
      selfHeal: true,
    },
  },
  namespace: namespace,
  source: ArgoAppSource.GENERATORS,
  recurse: true,
  autoUpdate: {
    images: [
      {
        image: image,
        strategy: "digest",
      },
    ],
  },
});

const secrets = new OpenBaoSecret(app, "secrets", {
  name: "secrets",
  namespace: namespace,
  keys: ["DATABASE_URL", "NEXTAUTH_SECRET"],
  refs: {
    AUTHENTIK_CLIENT_ID: { path: `${namespace}/authentik`, property: "client_id" },
    AUTHENTIK_CLIENT_SECRET: { path: `${namespace}/authentik`, property: "client_secret" },
  },
});

const aiSecrets = new OpenBaoSecret(app, "ai-secrets", {
  name: "ai",
  namespace: namespace,
  keys: ["CUSTOM_OPENAI_BASE_URL", "OPENAI_API_KEY"],
});

new AppPlus(app, `${name}-app`, {
  name: name,
  namespace: namespace,
  image: image,
  resources: {
    memory: {
      request: Size.mebibytes(512),
      limit: Size.gibibytes(6),
    },
    cpu: {
      request: Cpu.millis(200),
    },
  },
  ports: [port],
  extraEnv: {
    NEXTAUTH_URL: EnvValue.fromValue("https://bookmarks.cmdcentral.xyz/api/v1/auth"),
    NEXTAUTH_SECRET: EnvValue.fromSecretValue({
      secret: secrets.secret,
      key: "NEXTAUTH_SECRET",
    }),
    DATABASE_URL: EnvValue.fromSecretValue({
      secret: secrets.secret,
      key: "DATABASE_URL",
    }),
    NEXT_PUBLIC_DISABLE_REGISTRATION: EnvValue.fromValue("true"),
    NEXT_PUBLIC_CREDENTIALS_ENABLED: EnvValue.fromValue("false"), // disable non-SSO signin

    // Try LLM categorization on CF workers
    OPENAI_MODEL: EnvValue.fromValue("@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ...aiSecrets.toEnvValues(),
    // Linkwarden lists the tags by usage, and its own prompt prefers the earlier
    // ones and asks for at least one, so dev and tools end up on nearly everything.
    AI_EXISTING_TAGS_PROMPT: EnvValue.fromValue(heredoc`
      You are an expert Bookmark Manager AI. Match this webpage content to the most relevant existing tags.

      EXISTING TAGS (the order means nothing): {{tags}}

      STRICT RULES:
      1. Output ONLY a JSON array: ["Tag1", "Tag2", "Tag3"]
      2. Select at most 5 tags from the existing tags above. Fewer is better than a poor match.
      3. Tag the content's main subject only. Do not add a tag just because the page mentions a tool, technology, or related topic in passing.
      4. Prefer the most specific tags that fit. Use a broad tag such as dev, tools, or organization only when no specific tag fits, and never next to a specific one.
      5. Match the EXACT capitalization from the existing tags.
      6. Do not create new tags - only reuse existing ones.
      7. If no tag fits, output an empty array: []
      8. Skip any subject that has no tag without mentioning it. No explanations, comments, or markdown, inside or outside the array.

      Text: {{text}}

      Tags:
    `),

    // Authentik SSO
    NEXT_PUBLIC_AUTHENTIK_ENABLED: EnvValue.fromValue("true"),
    AUTHENTIK_CUSTOM_NAME: EnvValue.fromValue(BRAND.name),
    AUTHENTIK_ISSUER: EnvValue.fromValue("https://login.cmdcentral.xyz/application/o/bookmarks"),
    AUTHENTIK_CLIENT_ID: EnvValue.fromSecretValue({
      secret: secrets.secret,
      key: "AUTHENTIK_CLIENT_ID",
    }),
    AUTHENTIK_CLIENT_SECRET: EnvValue.fromSecretValue({
      secret: secrets.secret,
      key: "AUTHENTIK_CLIENT_SECRET",
    }),
  },
  livenessProbe: Probe.fromHttpGet("/", {
    port: port,
    initialDelaySeconds: Duration.seconds(5),
  }),
  readinessProbe: Probe.fromHttpGet("/", {
    port: port,
    initialDelaySeconds: Duration.seconds(5),
  }),

  volumes: [
    {
      name: "data",
      mountPath: "/data/data",
      props: {
        storage: Size.gibibytes(5),
        storageClassName: StorageClass.CEPH_RBD,
        accessModes: [PersistentVolumeAccessMode.READ_WRITE_ONCE],
      },
    },
  ],
});

app.synth();

NewKustomize(app.outdir);
