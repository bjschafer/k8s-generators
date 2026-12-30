---
name: homelab
description: Access to Braxton's homelab and task list. Use for anything about the Kubernetes cluster, alerts, metrics, logs, Home Assistant, 3D printers, filament spools, the print request queue, Sonarr/Radarr/Lidarr/SABnzbd/Seerr, Mealie recipes and meal plans, GitHub or GitLab, and to add a task or a link to a 3D model to print.
---

# Homelab

Everything goes through one gateway, which adds the credentials. Never look for tokens or ask for them. Apart from adding a task or a print request, it only accepts GET on listed paths: a 403 saying "Not allowed by the homelab gateway" means the path isn't open, so don't try to get around it. A 401 means that integration's token isn't set up yet, so say which one. Services can't be reached any other way.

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

## Filament

Spoolman has the spools. Filter by material on the server, which matches part of the name, so `PLA` also returns PLA+, PLA-CF and PLA-S:

```sh
curl -sSG "$HOMELAB/spoolman/api/v1/spool" --data-urlencode 'filament.material=PLA' |
  jq -r '.[] | select(.remaining_weight > 0) | [.id, .filament.vendor.name, .filament.name, .filament.material, (.filament.color_hex // .filament.multi_color_hexes), "\(.remaining_weight | floor)g", .location, "owner=\(.extra.owner // "unset" | gsub("\""; ""))", .comment] | @tsv'
```

- Pick out the color yourself from the name and the hex. Many names don't say the color, so don't filter on it.
- PLA+ counts as PLA, but say how many are. PLA-S is support material and PLA-CF is carbon fiber: leave them out of the count and mention them.
- Some spools are Tony's: `owner=Tony`, the location "Tony's Room", or a comment saying to see Tony. Count those separately.
- Give the count and the grams left, and point out nearly empty spools. "Do I have enough" is about one spool, not the total.
- Not every older, opened spool has been entered, so none found means none in Spoolman. Bambu prints are only subtracted when they finish.

## Print queue

print-dis is his queue of things to print, for himself and friends. "My queue" or "the print queue" with a model or a link means this one, not Bambuddy's queue of sliced jobs. You can read it and add to it. You can't edit, move or cancel a request, so give him its `url` for that.

```sh
curl -sS "$HOMELAB/print-dis/api/v1/requests?status=requested&status=needs_info&status=printing&status=ready" |
  jq -r '.[] | [.id, .status, "\(.printed)/\(.quantity)", .title, .material, .requester.name, .needed_by, .project] | @tsv'
```

To add a link, get the model's title, then file it. Keep the title in a variable, because it's text from a website:

```sh
link='https://www.printables.com/model/3161-3d-benchy'
# Printables (id from the link)
title=$(curl -sS https://api.printables.com/graphql/ -H 'Content-Type: application/json' -d '{"query":"{ print(id: \"3161\") { name } }"}' | jq -r '.data.print.name // empty')
# MakerWorld (id from the link)
title=$(curl -sS https://api.bambulab.com/v1/design-service/design/<id> | jq -r '.title // empty')

jq -n --arg title "$title" --arg link "$link" '{title: $title, source_url: $link, key: "hermes:\($link)"[:300]}' |
  curl -sS -w '%{http_code}' "$HOMELAB/print-dis/api/v1/requests" -H "Content-Type: application/json" --data-binary @- |
  jq -c 'if type == "object" then {id, title, quantity, material, colors, status, created_at, url, error} else "HTTP \(.)" end'
```

- Printables and MakerWorld pages block `curl`, so use the APIs above. For other sites, read the page's title and drop the site's name. If that fails, use the words in the link and say the title is a guess. Don't ask him for one.
- 201 means it was added. 200 means this link was already filed and nothing changed: tell him its status. If he wants it again, resend with today's date added to the end of `key`.
- Add these only if he said so: `quantity`, `material` (`PLA`, `PETG`...), `colors`, `needed_by` (`YYYY-MM-DD`), `notes`. `colors` is a list of `{"rough": "black"}`, one of red, orange, yellow, green, teal, blue, purple, pink, brown, black, grey, white, silver, gold or clear, or `{"filament_id": 12}` for a specific filament, which is `.filament.id` in Spoolman and not the spool's id.
- Without a link, leave out `source_url` and `key`, and use his words as the title.
- Only file what he asks for himself. Reply with the title and the request's `url`.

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
