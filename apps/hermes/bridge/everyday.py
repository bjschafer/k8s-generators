"""Everyday writes.

ACTIONS run on a direct request. PRIVILEGED is only for the approval bot, which
shows the action name and every argument before calling it, so each of those
takes arguments that identify their target to a person, and checks them against
the upstream before writing.
"""

import json
import re
from datetime import date

from common import ApiError, env, need, request

SEERR = "http://seerr.overseerr.svc.cluster.local:5055/api/v1"
PRINT_DIS = "http://print-dis.print-dis.svc.cluster.local:8080/api/v1"
SPOOLMAN = "http://spoolman.spoolman.svc.cluster.local:8000/api/v1"
HASS = "http://home-assistant.hass.svc.cluster.local:8123/api"
BAMBUDDY = "http://bambuddy.bambuddy.svc.cluster.local:8000/api/v1"
MEALIE = "http://mealie.mealie.svc.cluster.local:9000/api"
NETBOX = "http://netbox.netbox.svc.cluster.local:8080/api"

KLIPPER = {
    "trident": "http://trident.cmdcentral.xyz:7125",
    "pandora": "http://pandora.cmdcentral.xyz:7125",
}
PRINT_STATUSES = ("requested", "needs_info", "printing", "ready", "delivered", "cancelled")
DEVICE_STATUSES = ("offline", "active", "planned", "staged", "failed", "inventory", "decommissioning")
# Fixed, because other climate entities include a car's preconditioning.
THERMOSTAT = "climate.upstairs"
THERMOSTAT_MIN_F = 60
THERMOSTAT_MAX_F = 78
# Lights Home Assistant exposes as switches. Listed by name, because switch.*
# also covers the server room outlets, camera settings and the car.
LIGHT_SWITCHES = (
    "switch.downstairs_hallway_main_lights",
    "switch.front_porch_overhead_light",
    "switch.garage_lights",
    "switch.hallway_lights",
    "switch.patio_string_lights",
    "switch.stairs_lights",
)
# Listed by name, because fan.* also covers the Bambu printer's cooling fans.
FANS = ("fan.living_room_ceiling_fan", "fan.air_purifier", "fan.downstairs_air_purifier")
VACUUM = "vacuum.downstairs_robit"
VACUUM_SERVICES = {"start": "start", "pause": "pause", "dock": "return_to_base"}
GARAGE_DOORS = {
    "workshop": ("cover.opengarage", "the workshop garage door"),
    "braxton": ("cover.braxton_s_side", "the garage door on Braxton's side"),
    "jackie": ("cover.jackie_s_side", "the garage door on Jackie's side"),
}


def _keys(args, required, optional=()):
    need(isinstance(args, dict), "Arguments must be an object")
    missing = set(required) - args.keys()
    need(not missing, f"Missing: {', '.join(sorted(missing))}")
    extra = args.keys() - set(required) - set(optional)
    need(not extra, f"Unknown arguments: {', '.join(sorted(extra))}")


def _int(value, name, low=1, high=2**31 - 1):
    need(type(value) is int and low <= value <= high, f"{name} must be an integer from {low} to {high}")
    return value


def _number(value, name, low, high):
    need(type(value) in (int, float) and low <= value <= high, f"{name} must be a number from {low} to {high}")
    return value


def _text(value, name, limit=200):
    need(
        isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable(),
        f"{name} must be a non-empty line of at most {limit} characters",
    )
    return value


def _choice(value, name, choices):
    need(isinstance(value, str) and value in choices, f"{name} must be one of: {', '.join(choices)}")
    return value


def _bearer(name):
    return {"Authorization": f"Bearer {env(name)}"}


def seerr_request(args):
    _keys(args, ("media_type", "tmdb_id"), ("seasons",))
    kind = _choice(args["media_type"], "media_type", ("movie", "tv"))
    body = {"mediaType": kind, "mediaId": _int(args["tmdb_id"], "tmdb_id")}
    if kind == "movie":
        need("seasons" not in args, "seasons is only for tv")
    else:
        seasons = args.get("seasons")
        if seasons != "all":
            need(isinstance(seasons, list) and 0 < len(seasons) <= 100, 'tv needs seasons: "all" or a list of numbers')
            for season in seasons:
                _int(season, "season", 0, 1000)
        body["seasons"] = seasons
    result = request(f"{SEERR}/request", method="POST", headers={"X-Api-Key": env("SEERR_API_KEY")}, data=body, timeout=30)
    # Seerr answers 202 with only a message when there is nothing left to request.
    if "id" not in result:
        return {"created": False, "message": result.get("message")}
    return {"created": True, "id": result["id"], "status": result.get("status")}


def print_request_status(args):
    _keys(args, ("id", "status"))
    request_id = _int(args["id"], "id")
    status = _choice(args["status"], "status", PRINT_STATUSES)
    result = request(
        f"{PRINT_DIS}/requests/{request_id}/status",
        method="POST",
        headers=_bearer("PRINT_DIS_TOKEN"),
        data={"status": status},
    )
    return {key: result.get(key) for key in ("id", "title", "status", "url")}


def spool_add(args):
    _keys(args, ("filament_id",), ("initial_weight", "remaining_weight", "location", "lot_nr", "comment"))
    body = {"filament_id": _int(args["filament_id"], "filament_id")}
    for key in ("initial_weight", "remaining_weight"):
        if key in args:
            body[key] = _number(args[key], key, 0, 10000)
    if "initial_weight" in body and "remaining_weight" in body:
        need(body["remaining_weight"] <= body["initial_weight"], "remaining_weight exceeds initial_weight")
    for key in ("location", "lot_nr", "comment"):
        if key in args:
            body[key] = _text(args[key], key, 64 if key != "comment" else 1024)
    return _spool(request(f"{SPOOLMAN}/spool", method="POST", data=body))


def spool_update(args):
    _keys(args, ("spool_id",), ("remaining_weight", "location", "archived"))
    url = f'{SPOOLMAN}/spool/{_int(args["spool_id"], "spool_id")}'
    body = {}
    if "remaining_weight" in args:
        body["remaining_weight"] = _number(args["remaining_weight"], "remaining_weight", 0, 10000)
    if "location" in args:
        body["location"] = _text(args["location"], "location", 64)
    if "archived" in args:
        need(type(args["archived"]) is bool, "archived must be true or false")
        body["archived"] = args["archived"]
    need(body, "Give remaining_weight, location or archived")
    before = request(url)
    if "remaining_weight" in body:
        # Spoolman stores the used weight, so it would silently turn a larger
        # value into a full spool.
        full = before.get("initial_weight", before["filament"].get("weight"))
        need(full is None or body["remaining_weight"] <= full, "remaining_weight exceeds the spool's full weight")
    return {"before": _spool(before), "after": _spool(request(url, method="PATCH", data=body))}


def _spool(spool):
    filament = spool.get("filament", {})
    return {
        "id": spool["id"],
        "filament": filament.get("name"),
        "vendor": filament.get("vendor", {}).get("name"),
        "material": filament.get("material"),
        "remaining_weight": spool.get("remaining_weight"),
        "location": spool.get("location"),
        "archived": spool.get("archived"),
    }


def _hass_state(entity_id):
    state = request(f"{HASS}/states/{entity_id}", headers=_bearer("HASS_TOKEN"))
    if state.get("state") == "unavailable":
        raise ApiError(409, f"{entity_id} is unavailable")
    return state


def _turn(args):
    entity_id = args["entity_id"]
    need(type(args["on"]) is bool, "on must be true or false")
    # A service call for an entity that doesn't exist succeeds silently.
    _hass_state(entity_id)
    domain = entity_id.split(".")[0]
    service = "turn_on" if args["on"] else "turn_off"
    request(f"{HASS}/services/{domain}/{service}", method="POST", headers=_bearer("HASS_TOKEN"), data={"entity_id": entity_id})
    return {"entity_id": entity_id, "requested": "on" if args["on"] else "off"}


def light_set(args):
    _keys(args, ("entity_id", "on"))
    entity_id = args["entity_id"]
    need(
        isinstance(entity_id, str)
        and (entity_id in LIGHT_SWITCHES or re.fullmatch(r"light\.[a-z0-9_]{1,200}", entity_id)),
        f"entity_id must be a light.* entity or one of: {', '.join(LIGHT_SWITCHES)}",
    )
    return _turn(args)


def fan_set(args):
    _keys(args, ("entity_id", "on"))
    _choice(args["entity_id"], "entity_id", FANS)
    return _turn(args)


def vacuum_set(args):
    _keys(args, ("command",))
    command = _choice(args["command"], "command", tuple(VACUUM_SERVICES))
    previous = _hass_state(VACUUM)["state"]
    # Docking pauses a running vacuum first, which can take 10 seconds.
    request(
        f"{HASS}/services/vacuum/{VACUUM_SERVICES[command]}",
        method="POST",
        headers=_bearer("HASS_TOKEN"),
        data={"entity_id": VACUUM},
        timeout=30,
    )
    return {"entity_id": VACUUM, "previous": previous, "requested": command}


def garage_door_state(entity_id, fresh=False):
    """fresh asks the opener itself, instead of using Home Assistant's last poll.

    Home Assistant ignores a second fresh request within 10 seconds.
    """
    if fresh:
        request(
            f"{HASS}/services/homeassistant/update_entity",
            method="POST",
            headers=_bearer("HASS_TOKEN"),
            data={"entity_id": entity_id},
            timeout=40,
        )
    return _hass_state(entity_id)["state"]


def press_garage_close(entity_id):
    """Call once, only right after a fresh garage_door_state() says open.

    Home Assistant's OpenGarage "close" presses the opener's one button, so it
    opens a door that has closed since the last poll and stops a moving one.
    """
    request(
        f"{HASS}/services/cover/close_cover",
        method="POST",
        headers=_bearer("HASS_TOKEN"),
        data={"entity_id": entity_id},
        timeout=40,
    )


def thermostat_set(args):
    _keys(args, ("temperature_f",))
    target = _number(args["temperature_f"], "temperature_f", THERMOSTAT_MIN_F, THERMOSTAT_MAX_F)
    state = _hass_state(THERMOSTAT)
    previous = state.get("attributes", {}).get("temperature")
    # heat_cool has a low and a high target instead, and off has none.
    if state.get("state") not in ("heat", "cool") or previous is None:
        raise ApiError(409, f"Thermostat mode is {state.get('state')}; a single target only works in heat or cool")
    request(
        f"{HASS}/services/climate/set_temperature",
        method="POST",
        headers=_bearer("HASS_TOKEN"),
        data={"entity_id": THERMOSTAT, "temperature": target},
        timeout=30,
    )
    return {"mode": state["state"], "previous_f": previous, "requested_f": target}


def _klipper_control(command, states, args):
    _keys(args, ("printer", "job_id", "filename"))
    printer = _choice(args["printer"], "printer", tuple(KLIPPER))
    job_id = _text(args["job_id"], "job_id", 32)
    filename = _text(args["filename"], "filename", 500)
    base = KLIPPER[printer]
    jobs = request(f"{base}/server/history/list?limit=1&order=desc")["result"]["jobs"]
    stats = request(f"{base}/printer/objects/query?print_stats")["result"]["status"]["print_stats"]
    if not (
        jobs
        and jobs[0]["job_id"] == job_id
        and jobs[0]["status"] == "in_progress"
        and jobs[0]["filename"] == filename
        and stats["filename"] == filename
        and stats["state"] in states
    ):
        raise ApiError(409, f"{printer} is not running that job (state: {stats['state']}); nothing was done")
    # Moonraker answers only once the printer's macro has finished.
    request(f"{base}/printer/print/{command}", method="POST", timeout=90)
    return {"printer": printer, "job_id": job_id, "filename": filename, "done": command}


def klipper_pause(args):
    return _klipper_control("pause", ("printing",), args)


def klipper_cancel(args):
    return _klipper_control("cancel", ("printing", "paused"), args)


def _bambu_control(command, states, args):
    _keys(args, ("printer_id", "printer_name", "archive_id", "job_name"))
    printer_id = _int(args["printer_id"], "printer_id")
    printer_name = _text(args["printer_name"], "printer_name")
    archive_id = _int(args["archive_id"], "archive_id")
    job_name = _text(args["job_name"], "job_name", 500)
    # Its own key: the read key has no printer control scope.
    headers = {"X-API-Key": env("BAMBUDDY_CONTROL_API_KEY")}
    base = f"{BAMBUDDY}/printers/{printer_id}"
    status = request(f"{base}/status", headers=headers)
    if not (
        status.get("connected")
        and status.get("name") == printer_name
        and status.get("state") in states
        and status.get("current_archive_id") == archive_id
        and status.get("subtask_name") == job_name
    ):
        raise ApiError(409, f"That printer is not running that job (state: {status.get('state')}); nothing was done")
    request(f"{base}/print/{command}", method="POST", headers=headers, timeout=30)
    return {"printer": printer_name, "job_name": job_name, "sent": command}


def bambu_pause(args):
    return _bambu_control("pause", ("RUNNING",), args)


def bambu_cancel(args):
    return _bambu_control("stop", ("RUNNING", "PAUSE"), args)


def _netbox(path, **kwargs):
    token = env("NETBOX_TOKEN")
    scheme = "Bearer" if token.startswith("nbt_") else "Token"
    return request(f"{NETBOX}/{path}/", headers={"Authorization": f"{scheme} {token}"}, **kwargs)


def _netbox_device(args):
    device_id = _int(args["device_id"], "device_id")
    identity = _text(args["device"], "device")
    device = _netbox(f"dcim/devices/{device_id}")
    # Drives have no name, so the serial identifies them.
    if identity not in (device.get("name"), device.get("serial")):
        raise ApiError(409, f"Device {device_id} has neither that name nor that serial; nothing was done")
    return device_id, identity, device


def netbox_set_status(args):
    _keys(args, ("device_id", "device", "status"))
    status = _choice(args["status"], "status", DEVICE_STATUSES)
    device_id, identity, device = _netbox_device(args)
    _netbox(f"dcim/devices/{device_id}", method="PATCH", data={"status": status})
    return {"device": identity, "previous": device["status"]["value"], "status": status}


def netbox_set_location(args):
    _keys(args, ("device_id", "device", "location_id", "location"))
    location_id = _int(args["location_id"], "location_id")
    name = _text(args["location"], "location", 100)
    device_id, identity, device = _netbox_device(args)
    location = _netbox(f"dcim/locations/{location_id}")
    if location["name"] != name or location["site"]["id"] != device["site"]["id"]:
        raise ApiError(409, "That location's name or site does not match; nothing was done")
    _netbox(f"dcim/devices/{device_id}", method="PATCH", data={"location": location_id})
    return {"device": identity, "previous": (device.get("location") or {}).get("name"), "location": name}


def import_recipe(args):
    # Pass structured recipe text, never an arbitrary URL for the server to fetch.
    _keys(args, ("name", "ingredients", "steps"))
    recipe = {"@context": "https://schema.org", "@type": "Recipe", "name": _text(args["name"], "name")}
    for key, field in (("ingredients", "recipeIngredient"), ("steps", "recipeInstructions")):
        lines = args[key]
        need(isinstance(lines, list) and 0 < len(lines) <= 100, f"Expected 1 to 100 {key}")
        recipe[field] = [_text(line, key, 3000) for line in lines]
    slug = request(f"{MEALIE}/recipes/create/html-or-json", method="POST", headers=_bearer("MEALIE_TOKEN"),
                   data={"data": json.dumps(recipe)}, timeout=30)
    return {"slug": slug}


def plan_meal(args):
    _keys(args, ("date", "meal"), ("id", "recipe_id"))
    need(args.get("id") is not None or "recipe_id" in args, "A new entry needs a recipe_id")
    meal = _choice(args["meal"], "meal", ("breakfast", "lunch", "dinner", "side", "snack", "drink", "dessert"))
    try:
        day = date.fromisoformat(args["date"])
    except (ValueError, TypeError):
        raise ApiError(400, "Expected YYYY-MM-DD") from None
    url = f"{MEALIE}/households/mealplans"
    headers = _bearer("MEALIE_TOKEN")
    body = {}
    if "id" in args:
        url += f'/{_int(args["id"], "id")}'
        current = request(url, headers=headers)
        for key in ("id", "userId", "groupId", "title", "text", "recipeId", "recipeScale"):
            body[key] = current[key]
        if current.get("endDate"):
            duration = date.fromisoformat(current["endDate"]) - date.fromisoformat(current["date"])
            body["endDate"] = (day + duration).isoformat()
    if "recipe_id" in args:
        recipe = args["recipe_id"]
        need(isinstance(recipe, str) and re.fullmatch(r"[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", recipe),
             "Expected a recipe UUID")
        body["recipeId"] = recipe
    body.update(date=day.isoformat(), entryType=meal)
    result = request(url, method="PUT" if "id" in args else "POST", headers=headers, data=body)
    return {key: result[key] for key in ("id", "date", "entryType", "recipeId")}


ACTIONS = {
    "import_recipe": import_recipe,
    "plan_meal": plan_meal,
    "seerr_request": seerr_request,
    "print_request_status": print_request_status,
    "spool_add": spool_add,
    "spool_update": spool_update,
    "light_set": light_set,
    "fan_set": fan_set,
    "vacuum_set": vacuum_set,
}

PRIVILEGED = {
    "klipper_pause": klipper_pause,
    "klipper_cancel": klipper_cancel,
    "bambu_pause": bambu_pause,
    "bambu_cancel": bambu_cancel,
    "thermostat_set": thermostat_set,
    "netbox_set_status": netbox_set_status,
    "netbox_set_location": netbox_set_location,
}
