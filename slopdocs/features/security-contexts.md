---
name: security-contexts
description: Pod/container securityContext hardening audit — current rollout state, permanent opt-outs, and untested candidates for runAsNonRoot and readOnlyRootFilesystem
metadata:
  type: project
---

# Security Context Hardening

## Current State

`AppPlusProps` (`lib/app-plus.ts`) exposes two override props on top of the shared defaults:

- `securityContext?: PodSecurityContextProps`
- `containerSecurityContext?: ContainerSecurityContextProps`

They exist to opt an individual app out of `lib/consts.ts`'s `DEFAULT_SECURITY_CONTEXT` into something stricter — never to relax it further (see the comment directly above the props in `app-plus.ts`).

`lib/consts.ts` defines three:

- `DEFAULT_SECURITY_CONTEXT` — permissive (`ensureNonRoot: false`), plus the `RuntimeDefault` seccomp profile.
- `NONROOT_SECURITY_CONTEXT` — Phase 1 of the hardening rollout: `ensureNonRoot: true`, `RuntimeDefault` seccomp, all capabilities dropped. For images whose `USER` is a non-zero number.
- `NONROOT_SECURITY_CONTEXT_UID(user, group)` — the same with an explicit uid/gid. For images whose `USER` is a name, which the kubelet can't resolve, or whose entrypoint would otherwise start as root and step down.

None of them set `readOnlyRootFilesystem`, which is a separate future phase.

cdk8s-plus already injects `allowPrivilegeEscalation: false` and `privileged: false` everywhere by default, regardless of this rollout — that part needed no changes.

### Phase 1 (`runAsNonRoot`) — applied

The code is the list: `rg -l 'NONROOT_SECURITY_CONTEXT' apps lib`. To see what's left, look for rendered workloads in `dist/` with neither `runAsNonRoot: true` nor a non-zero `runAsUser`.

## Group B — Permanent `runAsNonRoot` opt-outs

These stay on `DEFAULT_SECURITY_CONTEXT`. Evidence gathered shows the image genuinely requires root, so there's no further work item here — re-verify only if the upstream image changes its entrypoint model:

- **All LSIO/s6 images** — sonarr, radarr, lidarr, sabnzbd, prowlarr, pfwiki/bookstack, manyfold, paperless-ngx. `s6-svscan` runs as PID 1 as root and does the PUID/PGID step-down itself; forcing non-root breaks that init path.
- **pure-ftpd** — needs root for privilege separation.
- **smtp/postfix** — `USER=root` by design.
- **immich** (all 3 workloads: server, microservices, machine-learning) — upstream doesn't support rootless operation.

## Group C — `NEEDS_RUNTIME_TEST`

Image runs as root today, but there's no _proven_ requirement for it the way there is for Group B. Untested — test one at a time, not as a batch, since a bad guess here breaks a running app:

| App                                                            | Notes                                                                                                                                                                                                                                                                                                         |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| bookmarks/linkwarden                                           | Best-effort guess, not yet probed                                                                                                                                                                                                                                                                             |
| home/starbase-80                                               | Best-effort guess, not yet probed                                                                                                                                                                                                                                                                             |
| homebox                                                        | **Best candidate.** Static Go binary, runs as root with no step-down — looks like an unexamined packaging default rather than a real requirement                                                                                                                                                              |
| paste/microbin                                                 | Same shape as homebox                                                                                                                                                                                                                                                                                         |
| wizarr                                                         | Runs `uv` as root; leans toward opt-out rather than fixable                                                                                                                                                                                                                                                   |
| romm                                                           | gunicorn/rq worker processes run as root continuously (not just at startup); leans toward opt-out                                                                                                                                                                                                             |
| navidrome                                                      | Binary runs as root, no step-down; docs mention UID/GID env vars, so may be fixable                                                                                                                                                                                                                           |
| klipper-exporter                                               | Low risk, just hasn't been gotten to                                                                                                                                                                                                                                                                          |
| unifi-exporter                                                 | Low risk, just hasn't been gotten to                                                                                                                                                                                                                                                                          |
| external-dns (main deployments, not the unifi-webhook sidecar) | `USER='0'` in the image, but it's a stateless Go binary — commonly run non-root elsewhere, likely just needs `runAsUser` set explicitly                                                                                                                                                                       |

## Future Phase: `readOnlyRootFilesystem`

Only print-dis sets it so far. Candidates once Phase 1 settles:

1. **Best candidates**: miniflux, noms — no volumes, external DB, nothing else likely to want to write to the rootfs.
2. **Next**: gotenberg, tika, atuin, cloudflared, exportarr — all need a `/tmp` `emptyDir` mounted first (these write to `/tmp` during normal operation).
3. **Effectively permanent opt-outs**: all the Group B apps (LSIO/s6, postfix, pure-ftpd) — same reasoning as the `runAsNonRoot` opt-out, a read-only rootfs would break the same root-required init/privilege-separation paths.

## Special Cases

- **`lib/mysql.ts`** runs as uid 999 from the start, skipping the entrypoint's root `chown` and step-down. `fsGroup` covers a fresh, root-owned volume on a new instance.
- **`lib/valkey.ts`** already pins `runAsUser: 999` explicitly — no change needed, already hardened.

## Verification Method

Verdicts above came from live probes against running pods, not just reading Dockerfiles:

- `kubectl exec <pod> -- id` and `cat /proc/1/status` to see what PID 1 and the app process actually run as at runtime.
- `skopeo inspect --config <image>` to check the image's declared `USER` field without pulling the full image.

Probes were run 2026-07-05. Re-verify before changing an image's pinned tag/digest, since a new upstream release can change the entrypoint model out from under a verdict recorded here.
