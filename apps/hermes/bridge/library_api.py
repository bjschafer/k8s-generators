"""Searches over the document, inventory, model and bookmark apps.

The only write is saving a bookmark. Recheck ownership and exclusions on
every read, even between Paperless permission updates.
"""

import ipaddress
import re
import socket
import time
from urllib.parse import urlencode, urlsplit

from common import ApiError, env, need, request

PAPERLESS = "http://paperless.paperless.svc.cluster.local:8000/api"
HOMEBOX = "http://homebox.homebox.svc.cluster.local:7745/api/v1"
NETBOX = "http://netbox.netbox.svc.cluster.local:8080/api"
MANYFOLD = "http://manyfold.manyfold.svc.cluster.local:3214"
MANYFOLD_PUBLIC = "https://models.cmdcentral.xyz"
MANYFOLD_TYPE = "application/vnd.manyfold.v0+json"
LINKWARDEN = "http://bookmarks.bookmarks.svc.cluster.local:3000/api/v1"

PAPERLESS_OWNER = 2  # bschafer
EXCERPT_CHARS = 1200
# Linkwarden fetches what it saves, from inside the cluster.
PRIVATE_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".lan",
    ".home.arpa",
    ".svc",
    ".cmdcentral.xyz",
    ".cmdcentral.net",
)

_manyfold_token = None
_manyfold_expires = 0.0


def _args(args, required, optional=()):
    need(isinstance(args, dict), "Arguments must be an object")
    missing = set(required) - args.keys()
    need(not missing, f"Missing: {', '.join(sorted(missing))}")
    extra = args.keys() - set(required) - set(optional)
    need(not extra, f"Unknown arguments: {', '.join(sorted(extra))}")


def _int(value, name, low=1, high=2**31 - 1):
    need(type(value) is int and low <= value <= high, f"{name} must be an integer from {low} to {high}")
    return value


def _text(value, name, limit=200):
    need(
        isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable(),
        f"{name} must be a non-empty line of at most {limit} characters",
    )
    return value.strip()


def _search_args(args):
    _args(args, ("query",), ("limit",))
    return _text(args["query"], "query"), _int(args.get("limit", 10), "limit", 1, 25)


def _clip(value, limit=300):
    return value[:limit] if value else value


def _name(value):
    return value.get("name") or value.get("display") if value else None


# Paperless


def _paperless(path, params):
    headers = {
        "Authorization": f"Token {env('PAPERLESS_TOKEN')}",
        # ALLOWED_HOSTS has the public name and localhost, not the service name.
        "Host": "localhost",
        "Accept": "application/json; version=10",
    }
    return request(f"{PAPERLESS}/{path}/?{urlencode(params)}", headers=headers)


def _private_tag():
    tags = _paperless("tags", {"name__iexact": "Private"})["results"]
    if len(tags) != 1 or tags[0]["name"].casefold() != "private" or tags[0]["owner"] != PAPERLESS_OWNER:
        raise ApiError(503, "Paperless needs the owner's Private tag visible to Hermes")
    return tags[0]["id"]


def _paperless_documents(private, params):
    result = _paperless("documents", {"owner__id": PAPERLESS_OWNER, "tags__id__none": private, **params})
    visible = [doc for doc in result["results"]
               if doc.get("owner") == PAPERLESS_OWNER and private not in doc["tags"]]
    return visible, bool(result.get("next"))


def _document_info(doc):
    return {"id": doc["id"], "title": doc["title"], "created": doc.get("created"),
            "url": f"https://paperless.cmdcentral.xyz/documents/{doc['id']}/details"}


def paperless_search(args):
    query, limit = _search_args(args)
    # The web worker's full-text index can lag behind permission changes.
    # Search the live rows, ranking title matches before OCR matches.
    private = _private_tag()
    found = {}
    more = False
    for field in ("title__icontains", "content__icontains"):
        documents, next_page = _paperless_documents(private, {
            field: query, "page_size": limit + 1, "fields": "id,title,created,owner,tags"
        })
        for doc in documents:
            found[doc["id"]] = _document_info(doc)
        more |= next_page
        if len(found) > limit:
            break
    return {"documents": list(found.values())[:limit], "more": more or len(found) > limit}


def paperless_excerpt(args):
    _args(args, ("id",), ("offset",))
    document_id = _int(args["id"], "id")
    offset = _int(args.get("offset", 0), "offset", 0, 10_000_000)
    documents, _ = _paperless_documents(
        _private_tag(),
        {"id__in": document_id, "fields": "id,title,created,owner,tags,content"}
    )
    doc = next((doc for doc in documents if doc["id"] == document_id), None)
    if doc is None:
        raise ApiError(404, "No visible document with that id")
    content = doc.get("content") or ""
    end = offset + EXCERPT_CHARS
    return {
        **_document_info(doc),
        "excerpt": content[offset:end],
        "next_offset": end if end < len(content) else None,
        "length": len(content),
    }


# Homebox


def homebox_search(args):
    query, limit = _search_args(args)
    result = request(
        f"{HOMEBOX}/entities?{urlencode({'q': query, 'page': 1, 'pageSize': limit})}",
        headers={"Authorization": f"Bearer {env('HOMEBOX_API_KEY')}"},
    )
    items = [
        {
            "id": item["id"],
            "asset_id": item.get("assetId"),
            "name": item["name"],
            "description": _clip(item.get("description")),
            "quantity": item.get("quantity"),
            "location": _name(item.get("parent")),
            "tags": [tag["name"] for tag in item.get("tags") or []],
        }
        for item in result["items"]
    ]
    return {"items": items, "total": result.get("total")}


# NetBox


def _netbox(path, params):
    token = env("NETBOX_TOKEN")
    scheme = "Bearer" if token.startswith("nbt_") else "Token"
    return request(
        f"{NETBOX}/dcim/{path}/?{urlencode(params, doseq=True)}",
        headers={"Authorization": f"{scheme} {token}"},
    )


def _device(device):
    kind = device.get("device_type") or {}
    return {
        "id": device["id"],
        "name": device.get("name"),
        "serial": device.get("serial"),
        "manufacturer": _name(kind.get("manufacturer")),
        "model": kind.get("model"),
        "role": _name(device.get("role")),
        "status": (device.get("status") or {}).get("value"),
        "site": _name(device.get("site")),
        "rack": _name(device.get("rack")),
        "position": device.get("position"),
        "parent": _name(device.get("parent_device")),
    }


def netbox_devices(args):
    query, limit = _search_args(args)
    result = _netbox("devices", {"q": query, "limit": limit})
    return {"devices": [_device(device) for device in result["results"]], "total": result.get("count")}


def netbox_locations(args):
    query, limit = _search_args(args)
    result = _netbox("locations", {"q": query, "limit": limit})
    return {"locations": [
        {"id": row["id"], "name": row["name"], "site": _name(row["site"])}
        for row in result["results"]
    ]}


def netbox_bays(args):
    _args(args, ("device_id",))
    result = _netbox("device-bays", {"device_id": _int(args["device_id"], "device_id"), "limit": 100})
    installed = [bay["installed_device"]["id"] for bay in result["results"] if bay.get("installed_device")]
    # The bay only names its device, and drives have no name: fetch serials and models.
    devices = {}
    if installed:
        for device in _netbox("devices", {"id": installed, "limit": 100})["results"]:
            devices[device["id"]] = _device(device)
    bays = []
    for bay in result["results"]:
        device = devices.get((bay.get("installed_device") or {}).get("id"))
        bays.append(
            {
                "bay_id": bay["id"],
                "name": bay["name"],
                "label": bay.get("label"),
                "installed": device
                and {key: device[key] for key in ("id", "name", "serial", "manufacturer", "model", "status")},
            }
        )
    return {"bays": bays, "more": bool(result.get("next"))}


# Manyfold


def _manyfold(path):
    global _manyfold_token, _manyfold_expires
    # The token endpoint allows 10 calls in 3 minutes, so keep the token.
    if time.monotonic() >= _manyfold_expires:
        grant = {
            "grant_type": "client_credentials",
            "client_id": env("MANYFOLD_CLIENT_ID"),
            "client_secret": env("MANYFOLD_CLIENT_SECRET"),
            "scope": "read",
        }
        issued = request(
            f"{MANYFOLD}/oauth/token",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=urlencode(grant).encode(),
        )
        _manyfold_token = issued["access_token"]
        _manyfold_expires = time.monotonic() + issued["expires_in"] - 60
    return request(
        f"{MANYFOLD}{path}",
        headers={"Authorization": f"Bearer {_manyfold_token}", "Accept": MANYFOLD_TYPE},
    )


def _manyfold_ref(ref):
    model_id = ref["@id"].rstrip("/").rsplit("/", 1)[-1]
    return {"id": model_id, "name": ref.get("name"), "url": f"{MANYFOLD_PUBLIC}/models/{model_id}"}


def manyfold_search(args):
    query, limit = _search_args(args)
    # Manyfold answers these with a redirect to following or importing, not a search.
    need(not set(query) & set("@:"), "query can't contain @ or :")
    result = _manyfold(f"/models?{urlencode({'q': query})}")
    return {"models": [_manyfold_ref(m) for m in result["member"][:limit]], "total": result.get("totalItems")}


def manyfold_model(args):
    _args(args, ("id",))
    model_id = args["id"]
    need(isinstance(model_id, str) and re.fullmatch(r"[A-Za-z0-9]{1,32}", model_id), "id must be a model id")
    model = _manyfold(f"/models/{model_id}")
    files = model.get("hasPart") or []
    return {
        "id": model_id,
        "name": model.get("name"),
        "url": f"{MANYFOLD_PUBLIC}/models/{model_id}",
        "caption": model.get("caption"),
        "description": _clip(model.get("description"), 1500),
        "license": model.get("spdx:license"),
        "tags": model.get("keywords"),
        "links": [link.get("url") for link in model.get("links") or []],
        "files": [file.get("name") for file in files[:30]],
        "file_count": len(files),
    }


# Linkwarden


def _linkwarden(path, **kwargs):
    headers = {"Authorization": f"Bearer {env('LINKWARDEN_TOKEN')}"}
    return request(f"{LINKWARDEN}/{path}", headers=headers, **kwargs)


def _link(link):
    return {
        "id": link["id"],
        "name": link.get("name"),
        "url": link.get("url"),
        "description": _clip(link.get("description")),
        "tags": [tag["name"] for tag in link.get("tags") or []],
        "saved": link.get("createdAt"),
    }


def linkwarden_search(args):
    query, limit = _search_args(args)
    result = _linkwarden(f"search?{urlencode({'searchQueryString': query})}")
    return {"links": [_link(link) for link in result["data"]["links"][:limit]]}


def _public_url(value):
    # Backslashes, spaces and user info are read differently by Linkwarden's URL
    # parser than by this one, so none of them get through.
    need(
        isinstance(value, str)
        and len(value) <= 2048
        and value.isprintable()
        and " " not in value
        and "\\" not in value
        and value.lower().startswith(("http://", "https://")),
        "url must be an http or https URL",
    )
    netloc = re.fullmatch(r"([A-Za-z0-9._-]+)(?::([0-9]{1,5}))?", urlsplit(value).netloc)
    need(netloc, "url must have a plain hostname, without user info or an IP literal")
    host = netloc[1].lower().rstrip(".")
    port = int(netloc[2] or 443)
    labels = host.split(".")
    # An alphabetic last label rules out every way of writing an IPv4 address.
    need(
        len(labels) > 1
        and all(labels)
        and re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]+", labels[-1])
        and not f".{host}".endswith(PRIVATE_SUFFIXES)
        and 0 < port < 65536,
        "url must point to a public host",
    )
    try:
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ApiError(400, "url host does not resolve") from None
    addresses = [ipaddress.ip_address(info[4][0]) for info in resolved]
    need(all(a.is_global and not a.is_multicast for a in addresses), "url must point to a public host")
    return value


def linkwarden_save(args):
    _args(args, ("url",), ("name", "tags"))
    body = {"url": _public_url(args["url"])}
    if "name" in args:
        body["name"] = _text(args["name"], "name")
    if "tags" in args:
        tags = args["tags"]
        need(isinstance(tags, list) and len(tags) <= 5, "tags must be a list of at most 5 names")
        body["tags"] = [{"name": _text(tag, "tag", 50)} for tag in tags]
    # Linkwarden fetches the page's title before it answers.
    link = _linkwarden("links", method="POST", data=body, timeout=30)["response"]
    return _link(link)


ACTIONS = {
    "netbox_locations": netbox_locations,
    "paperless_search": paperless_search,
    "paperless_excerpt": paperless_excerpt,
    "homebox_search": homebox_search,
    "netbox_devices": netbox_devices,
    "netbox_bays": netbox_bays,
    "manyfold_search": manyfold_search,
    "manyfold_model": manyfold_model,
    "linkwarden_search": linkwarden_search,
    "linkwarden_save": linkwarden_save,
}
