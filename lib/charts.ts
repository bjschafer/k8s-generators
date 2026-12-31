import { execFileSync } from "child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, renameSync, rmSync } from "fs";
import { homedir } from "os";
import { join } from "path";

export interface ChartRef {
  readonly chart: string;
  readonly repo: string;
  /** Exact version, never a range: a cached archive is never re-resolved. */
  readonly version: string;
}

// Outside the repo so every checkout and worktree shares it. CI persists this
// path between runs (.github/workflows/ci.yaml), so the two must agree.
const CACHE_DIR = join(
  process.env.XDG_CACHE_HOME || join(homedir(), ".cache"),
  "k8s-generators",
  "charts",
);

const RETRY_DELAYS_MS = [2_000, 5_000, 10_000];

/**
 * Path to a chart's .tgz, downloaded only the first time a version is asked for.
 *
 * `helm template --repo` refetches the repo index and the archive on every
 * render and never reads its own cache back, so without this a GitHub 5xx fails
 * a build that changed nothing.
 */
export function cachedChart({ chart, repo, version }: ChartRef): string {
  const dir = join(CACHE_DIR, repo.replace(/^https?:\/\//, "").replace(/[^\w.-]+/g, "-"));
  const archive = join(dir, `${chart}-${version}.tgz`);
  if (existsSync(archive)) return archive;

  mkdirSync(dir, { recursive: true });
  // Same filesystem as the final path, so the rename is atomic and an
  // interrupted or concurrent build can't leave a partial archive behind.
  const tmp = mkdtempSync(join(dir, ".pull-"));
  try {
    pullWithRetry({ chart, repo, version }, tmp);
    // Helm names the file after the chart's own version string, which can
    // differ from the one requested (cert-manager's has a leading "v").
    const [pulled] = readdirSync(tmp);
    renameSync(join(tmp, pulled), archive);
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
  return archive;
}

function pullWithRetry({ chart, repo, version }: ChartRef, destination: string): void {
  for (let attempt = 0; ; attempt++) {
    try {
      execFileSync(
        "helm",
        ["pull", chart, "--repo", repo, "--version", version, "--destination", destination],
        { stdio: ["ignore", "ignore", "pipe"] },
      );
      return;
    } catch (err) {
      const delay = RETRY_DELAYS_MS[attempt];
      // A missing chart or version (404 included) won't appear by waiting.
      if (delay === undefined || /not found/i.test(String(err))) throw err;
      console.error(`${chart}@${version}: download failed, retrying in ${delay / 1000}s`);
      // Construct constructors are synchronous, so this has to block.
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, delay);
    }
  }
}
