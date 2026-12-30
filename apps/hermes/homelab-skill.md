---
name: homelab
description: Access to Braxton's homelab and task list. Use for anything about the Kubernetes cluster, alerts, metrics, logs, Home Assistant, 3D printers, Sonarr/Radarr/Lidarr/SABnzbd/Seerr, Mealie recipes and meal plans, GitHub or GitLab, and to add a task.
---

# Homelab

Everything goes through one gateway, which adds the credentials. Never look for tokens or ask for them. Apart from adding a task, it only accepts GET on listed paths: a 403 saying "Not allowed by the homelab gateway" means the path isn't open, so don't try to get around it. A 401 means that integration's token isn't set up yet, so say which one. Services can't be reached any other way.

```sh
curl -sS "$HOMELAB/<service>/<path>"
```

Responses can be large, so cut them down with `jq` before reading them. Don't use `python3 -c` or heredocs: they need approval, and alert and scheduled runs have nobody to give it.

## Tasks

Adds to the backlog of his task list, tasks.cmdcentral.net. Adding is all you can do: you can't read, finish, schedule or remove tasks, so say so if he asks.

```sh
jq -n --arg title "Replace the furnace filter" '{title: $title, source: "hermes"}' |
  curl -sS -X POST "$HOMELAB/tasks/items" -H "Content-Type: application/json" -H "Idempotency-Key: <unique per request>" --data-binary @- | jq '{title, note, due_at, error, message}'
```

- `title` is what he said, without the "add a task to" part. Don't reword, split or expand it.
- Add `note` or `due_at` (`YYYY-MM-DD`) only if he gave one. Never infer a due date.
- Reuse the same `Idempotency-Key` if you retry. Confirm with the title that came back.
- For "remind me at 3", schedule a reminder instead.

## Kubernetes

`kubectl` is set up and read-only. Secrets and ConfigMaps aren't readable.

```sh
kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded
kubectl -n <ns> describe pod <pod>
kubectl -n <ns> logs <pod> --tail=100 [--previous]
kubectl get events -A --sort-by=.lastTimestamp | tail -30
kubectl -n argocd get applications.argoproj.io
kubectl top nodes
```

Namespaces are usually named after the app. Argo CD deploys everything from the k8s-generators repo.

## Alerts, metrics, logs

```sh
curl -sS "$HOMELAB/alerts/api/v2/alerts?active=true&silenced=false&inhibited=false"
curl -sSG "$HOMELAB/metrics/api/v1/query" --data-urlencode 'query=up == 0'
curl -sSG "$HOMELAB/metrics/api/v1/query_range" --data-urlencode 'query=...' -d start=-6h -d step=5m
curl -sSG "$HOMELAB/logs/select/logsql/query" --data-urlencode 'query=_time:1h kubernetes.pod_namespace:media error' -d limit=50
```

Metrics are VictoriaMetrics (PromQL/MetricsQL) and logs are VictoriaLogs (LogsQL). Always give log queries a `_time` filter and a limit. If a field name returns nothing, list the real ones with `/logs/select/logsql/field_names?query=_time:5m`.

## Home Assistant

```sh
curl -sS "$HOMELAB/hass/api/states"              # large: filter by entity_id prefix
curl -sS "$HOMELAB/hass/api/states/<entity_id>"
curl -sS "$HOMELAB/hass/api/history/period?filter_entity_id=<entity_id>&minimal_response"
```

## 3D printers

- `trident` (Voron Trident) and `pandora` (V0) run Klipper with Moonraker:

  ```sh
  curl -sS "$HOMELAB/trident/printer/objects/query?print_stats&display_status&extruder&heater_bed&virtual_sdcard"
  curl -sS "$HOMELAB/trident/server/history/list?limit=5"
  ```

  A connection error usually just means the printer is switched off.

  Trident has a camera, mounted upside down. To look at it, save a flipped still and open the file with `vision_analyze`; add `MEDIA:/opt/data/cache/scratch/trident.jpg` to the reply to send him the picture:

  ```sh
  curl -sS --fail "$HOMELAB/trident/camera" | ffmpeg -y -loglevel error -i - -vf hflip,vflip /opt/data/cache/scratch/trident.jpg
  ```

  Say what's actually visible. If the print isn't in frame or the image is too blurry to judge, say that instead of guessing.
- The Bambu printers (H2D and P3C) are in Bambuddy: `/bambuddy/api/v1/printers/`, `/bambuddy/api/v1/printers/<id>/status`, `/bambuddy/api/v1/archives/slim`, `/bambuddy/api/v1/queue/`.

  `hms_errors` in the raw status includes internal codes that neither the printer nor Bambuddy shows. Only report the ones this keeps, and don't mention or look up the rest:

  ```sh
  curl -sS "$HOMELAB/bambuddy/api/v1/printers/<id>/status" | jq '[.hms_errors[] | select(.severity >= 1 and ((.actions | length) > 0 or (.description != null and .severity != 3)))]'
  ```

## Media

- `/sonarr/api/v3/`, `/radarr/api/v3/`: `series` or `movie`, `queue`, `calendar?start=&end=`, `wanted/missing`, `history`, `health`, `diskspace`
- `/lidarr/api/v1/`: `artist`, `album`, `queue`, `wanted/missing`, `history`, `health`
- `/sabnzbd/queue`, `/sabnzbd/history` (no parameters)
- `/seerr/api/v1/request?take=20&sort=added`, `/seerr/api/v1/search?query=`

## Mealie

- `/mealie/api/recipes?search=&perPage=20`, `/mealie/api/recipes/<slug>`
- `/mealie/api/households/mealplans?start_date=&end_date=`, `/mealie/api/households/mealplans/today`
- `/mealie/api/households/shopping/lists`

## GitHub and GitLab

He's `bjschafer` on GitHub. GitLab is self-hosted.

- `/github/<any api.github.com path>`, e.g. `/github/repos/bjschafer/k8s-generators/actions/runs?per_page=5`
- `/gitlab/api/v4/projects?membership=true&order_by=last_activity_at`, `/gitlab/api/v4/projects/<id>/pipelines`
