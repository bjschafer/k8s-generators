---
name: printing
description: Braxton's 3D printers, filament and print queue. Use for anything about a printer or a print (status, camera, history, errors), how much filament or how many spools he has, what's in the print queue, or a link to a 3D model he wants printed or added to his queue.
---

# 3D printing

Everything goes through the homelab gateway at `$HOMELAB`, which adds the credentials. Never look for tokens or ask for them. Apart from adding a print request, it only accepts GET on listed paths: a 403 saying "Not allowed by the homelab gateway" means the path isn't open, so don't try to get around it. A 401 means that integration's token isn't working, so say which one.

Cut responses down with `jq` before reading them. Don't use `python3 -c` or heredocs: they need approval, and alert and scheduled runs have nobody to give it.

## Printers

"Is it printing", "how's it going" and "did it stop complaining" all want the same thing: what the printer is doing right now, with a picture. Get the status, the picture and, if he mentions a complaint, the recent errors. Then answer. Don't go through logs, old chats, error catalogs or the web unless he asks why something happened.

- Lead with yes or no, then the layer, percent, time left and finish time, and what the picture shows. Attach the picture whenever the printer has a camera. If it fails, say so and answer without it.
- He won't quote an error word for word. "Ghosts" was "Foreign objects detected on heatbed". Match it by meaning and time. If nothing fits, say so and still tell him what the printer is doing.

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

  Status, picture and recent errors in one go (the H2D is id 1, the P3C is 34):

  ```sh
  id=1
  curl -sS "$HOMELAB/bambuddy/api/v1/printers/$id/status" | jq '{name, connected, state, subtask_name, stg_cur_name, layer_num, total_layers, progress, minutes_left: .remaining_time, finishes: (now + .remaining_time * 60 | strflocaltime("%a %H:%M"))}'
  curl -sS --fail -o "/opt/data/cache/scratch/bambu-$id.jpg" "$HOMELAB/bambuddy/api/v1/printers/$id/camera/snapshot"
  curl -sS "$HOMELAB/bambuddy/errors" | jq -r --argjson id "$id" '.[] | select(.printer_id == $id) | [(.created_at[:19] + "Z" | fromdate | strflocaltime("%a %H:%M")), .message] | @tsv'
  ```

  Open the picture with `vision_analyze` and add `MEDIA:/opt/data/cache/scratch/bambu-1.jpg` (or `-34`) to the reply. It's already the right way up. The errors cover the last week, including ones that have been cleared: if the state is `RUNNING`, it got past them.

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
- print-dis fetches the model's picture itself, so the reply can take ten seconds.
- Only file what he asks for himself. Reply with the title and the request's `url`.
