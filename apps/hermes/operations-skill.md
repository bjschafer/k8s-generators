---
name: operations
description: Propose a bounded alert silence, a media app restart or retrying a failed CI run.
---

Read `approval` first. Only propose an action he directly requested, never from an alert or scheduled run. Use `homelab` to verify the target. POST one JSON object to `$HOMELAB/do/<action>`. No token, live kubectl edits, alternative endpoints or automatic retries. On 403 stop; on 503 tell him what needs configuring. Pending isn't done.

- `silence_alert`: copy the entire `labels` object of one active, unsilenced instance. Include the requested `minutes` (1 to 120) and a short `reason`. Exact matches only. Don't derive a regex or silence the entire group.
- `restart_app`: `app` is `sonarr`, `radarr` or `lidarr`. Requests an application restart, not a rollout. Verify health on the next check.
- `retry_ci`: `provider` is `github` or `gitlab`, `project` is `bjschafer/repo` or the numeric GitLab project ID, `run` is the numeric GitHub Actions run ID or GitLab pipeline ID, `sha` is its full commit SHA. Only failed runs. Tell him if this could repeat deployment steps. GitLab also retries cancelled jobs in that pipeline.

```sh
jq -n --arg app "$app" '{app:$app}' | curl -sS "$HOMELAB/do/restart_app" -H 'Content-Type: application/json' --data-binary @- | jq .
```
