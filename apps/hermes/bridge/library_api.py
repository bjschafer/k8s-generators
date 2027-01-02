"""Searches over the document, inventory, model and bookmark apps.

Bookmarks are the only thing written to. Recheck ownership and exclusions on
every Paperless read, even between its permission updates.
"""

import ipaddress
import re
import socket
import time
from urllib.parse import quote, urlencode, urlsplit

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
PAGE_CHARS = 8000
TAGGING_METHODS = ("disabled", "generate", "existing", "predefined")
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
        "collection": _name(link.get("collection")),
        "pinned": bool(link.get("pinnedBy")),
        "saved": link.get("createdAt"),
    }


def _tag(tag):
    return {"id": tag["id"], "name": tag["name"], "links": tag["_count"]["links"]}


def _collection(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "description": _clip(row.get("description")),
        "parent_id": row.get("parentId"),
        "links": row["_count"]["links"],
    }


def _ids(value):
    need(isinstance(value, list) and 1 <= len(value) <= 50, "ids must be a list of 1 to 50 ids")
    return list(dict.fromkeys(_int(item, "id") for item in value))


def _tag_names(value, name):
    need(isinstance(value, list) and len(value) <= 20, f"{name} must be a list of at most 20 names")
    return [_text(tag, name, 50) for tag in value]


def _description(value):
    need(isinstance(value, str) and len(value) <= 2048, "description must be at most 2048 characters")
    return value


def _get_link(link_id):
    try:
        return _linkwarden(f"links/{link_id}")["response"]
    except ApiError as error:
        # Linkwarden answers 401 for a missing bookmark as well as a bad token.
        if error.status == 401:
            raise ApiError(404, f"No bookmark {link_id}, or Linkwarden refused the token") from None
        raise


def _get_collections():
    return {row["id"]: row for row in _linkwarden("collections")["response"]}


def _get_collection(collections, collection_id):
    if collection_id not in collections:
        raise ApiError(404, f"No collection {collection_id}")
    return collections[collection_id]


def _get_tags(search=None):
    tags = []
    # Linkwarden decodes the search a second time.
    params = {"search": quote(search, safe="")} if search else {}
    while True:
        page = _linkwarden(f"tags?{urlencode(params)}")["data"]
        tags += page["tags"]
        if not page["nextCursor"]:
            return tags
        params["cursor"] = page["nextCursor"]


def _tag_named(name):
    return next((tag for tag in _get_tags(name) if tag["name"] == name), None)


def linkwarden_search(args):
    _args(args, (), ("query", "tag_id", "pinned", "collection_id", "oldest_first", "cursor", "limit"))
    # Without Meilisearch, Linkwarden ORs these together instead of narrowing.
    need(len(args.keys() & {"query", "tag_id", "pinned"}) <= 1, "Use only one of query, tag_id and pinned")
    need(args.get("pinned", True) is True, "pinned can only be true")
    need(type(args.get("oldest_first", False)) is bool, "oldest_first must be true or false")
    limit = _int(args.get("limit", 10), "limit", 1, 50)
    params = {"sort": 1 if args.get("oldest_first") else 0}
    if "query" in args:
        params["searchQueryString"] = _text(args["query"], "query")
    if "pinned" in args:
        params["pinnedOnly"] = "true"
    for name, param in (("tag_id", "tagId"), ("collection_id", "collectionId"), ("cursor", "cursor")):
        if name in args:
            params[param] = _int(args[name], name)
    result = _linkwarden(f"search?{urlencode(params)}")["data"]
    links = result["links"][:limit]
    # The cursor is the last link's id, so a page can be cut anywhere.
    cursor = links[-1]["id"] if len(result["links"]) > limit else result["nextCursor"]
    return {"links": [_link(link) for link in links], "next_cursor": cursor}


def linkwarden_read(args):
    _args(args, ("id",), ("offset",))
    offset = _int(args.get("offset", 0), "offset", 0, 10_000_000)
    link = _get_link(_int(args["id"], "id"))
    content = link.get("textContent") or ""
    end = offset + PAGE_CHARS
    return {
        **_link(link),
        "description": link.get("description"),
        "text": content[offset:end],
        "next_offset": end if end < len(content) else None,
        "length": len(content),
    }


def linkwarden_tags(args):
    _args(args, (), ("query",))
    tags = _get_tags(_text(args["query"], "query", 50) if "query" in args else None)
    return {"tags": sorted(map(_tag, tags), key=lambda tag: -tag["links"])}


def linkwarden_collections(args):
    _args(args, ())
    return {"collections": [_collection(row) for row in _get_collections().values()]}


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
    _args(args, ("url",), ("name", "description", "tags", "collection_id"))
    body = {"url": _public_url(args["url"])}
    if "name" in args:
        body["name"] = _text(args["name"], "name")
    if "description" in args:
        body["description"] = _description(args["description"])
    if "tags" in args:
        body["tags"] = [{"name": tag} for tag in _tag_names(args["tags"], "tags")]
    if "collection_id" in args:
        body["collection"] = {"id": _int(args["collection_id"], "collection_id")}
    # Linkwarden fetches the page's title before it answers.
    link = _linkwarden("links", method="POST", data=body, timeout=30)["response"]
    return _link(link)


def _update_link(link_id, changes, add, remove):
    link = _get_link(link_id)
    # The PUT replaces the whole bookmark, and an omitted tag is removed.
    body = {key: link.get(key) for key in ("id", "name", "url", "description", "icon", "iconWeight", "color")}
    body["collection"] = {key: link["collection"][key] for key in ("id", "ownerId")}
    dropped = {tag.casefold() for tag in remove}
    tags = [tag["name"] for tag in link["tags"] if tag["name"].casefold() not in dropped]
    body["tags"] = [{"name": tag} for tag in dict.fromkeys(tags + add)]
    body.update({key: changes[key] for key in ("name", "url", "description") if key in changes})
    if "collection" in changes:
        body["collection"] = changes["collection"]
    if "pinned" in changes:
        # Anything but the owner's own id unpins.
        body["pinnedBy"] = [{"id": link["collection"]["ownerId"]}] if changes["pinned"] else []
    return _link(_linkwarden(f"links/{link_id}", method="PUT", data=body)["response"])


def linkwarden_update(args):
    single = ("name", "url", "description")
    _args(args, ("ids",), (*single, "add_tags", "remove_tags", "collection_id", "pinned"))
    ids = _ids(args["ids"])
    need(len(args) > 1, "Nothing to change")
    need(len(ids) == 1 or not args.keys() & set(single), "name, url and description take one id at a time")
    changes = {}
    if "name" in args:
        changes["name"] = _text(args["name"], "name")
    if "url" in args:
        changes["url"] = _public_url(args["url"])
    if "description" in args:
        changes["description"] = _description(args["description"])
    if "pinned" in args:
        need(type(args["pinned"]) is bool, "pinned must be true or false")
        changes["pinned"] = args["pinned"]
    add = _tag_names(args.get("add_tags", []), "add_tags")
    remove = _tag_names(args.get("remove_tags", []), "remove_tags")
    if "collection_id" in args:
        target = _get_collection(_get_collections(), _int(args["collection_id"], "collection_id"))
        changes["collection"] = {key: target[key] for key in ("id", "ownerId")}
    updated, failed = [], []
    for link_id in ids:
        try:
            updated.append(_update_link(link_id, changes, add, remove))
        except ApiError as error:
            if len(ids) == 1:
                raise
            failed.append({"id": link_id, "error": error.message})
    return {"updated": updated, "failed": failed}


def linkwarden_delete(args):
    _args(args, ("ids",))
    ids = _ids(args["ids"])
    # Deletes have no undo, so the reply holds what it takes to save them again.
    links = [_link(_get_link(link_id)) for link_id in ids]
    _linkwarden("links", method="DELETE", data={"linkIds": ids})
    return {"deleted": links}


def linkwarden_archive(args):
    _args(args, ("id",))
    link = _get_link(_int(args["id"], "id"))
    need(link.get("url"), "This bookmark is a file, not a page")
    _public_url(link["url"])
    _linkwarden(f"links/{link['id']}/archive", method="PUT")
    return {"requested": _link(link)}


def linkwarden_tag_rename(args):
    _args(args, ("id", "name"))
    tag_id, name = _int(args["id"], "id"), _text(args["name"], "name", 50)
    if _tag_named(name):
        raise ApiError(409, "There is already a tag with that name. Merge them instead.")
    return _tag(_linkwarden(f"tags/{tag_id}", method="PUT", data={"name": name})["response"])


def linkwarden_tags_merge(args):
    _args(args, ("ids", "name"))
    ids, name = _ids(args["ids"]), _text(args["name"], "name", 50)
    merged = [_tag(_linkwarden(f"tags/{tag_id}")["response"]) for tag_id in ids]
    # Linkwarden creates the result, which fails if a tag left out has its name.
    existing = _tag_named(name)
    if existing and existing["id"] not in ids:
        merged.append(_tag(existing))
    data = {"tagIds": [tag["id"] for tag in merged], "newTagName": name}
    new = _linkwarden("tags/merge", method="PUT", data=data)["response"]
    return {"merged": merged, "tag": _tag(_linkwarden(f"tags/{new['id']}")["response"])}


def linkwarden_tags_delete(args):
    _args(args, ("ids",))
    ids = _ids(args["ids"])
    tags = [_tag(_linkwarden(f"tags/{tag_id}")["response"]) for tag_id in ids]
    _linkwarden("tags", method="DELETE", data={"tagIds": ids})
    return {"deleted": tags}


def linkwarden_collection_create(args):
    _args(args, ("name",), ("description", "parent_id"))
    body = {"name": _text(args["name"], "name")}
    if "description" in args:
        body["description"] = _description(args["description"])
    if "parent_id" in args:
        body["parentId"] = _int(args["parent_id"], "parent_id")
    return _collection(_linkwarden("collections", method="POST", data=body)["response"])


def linkwarden_collection_update(args):
    _args(args, ("id",), ("name", "description", "parent_id"))
    need(len(args) > 1, "Nothing to change")
    row = _get_collection(_get_collections(), _int(args["id"], "id"))
    # The PUT replaces the members. Sharing isn't something to change from here.
    members = [{key: member[key] for key in ("userId", "canCreate", "canUpdate", "canDelete")}
               for member in row["members"]]
    body = {"id": row["id"], "name": row["name"], "members": members}
    if "name" in args:
        body["name"] = _text(args["name"], "name")
    if "description" in args:
        body["description"] = _description(args["description"])
    if "parent_id" in args:
        parent = args["parent_id"]
        body["parentId"] = "root" if parent is None else _int(parent, "parent_id")
    return _collection(_linkwarden(f"collections/{row['id']}", method="PUT", data=body)["response"])


def linkwarden_collection_delete(args):
    _args(args, ("id",))
    collections = _get_collections()
    row = _get_collection(collections, _int(args["id"], "id"))
    # Linkwarden would delete everything inside along with it.
    if row["_count"]["links"] or any(other["parentId"] == row["id"] for other in collections.values()):
        raise ApiError(409, "The collection isn't empty. Move or delete what's in it first.")
    _linkwarden(f"collections/{row['id']}", method="DELETE")
    return {"deleted": _collection(row)}


def _tagging(user):
    return {"method": user["aiTaggingMethod"].lower(), "predefined_tags": user["aiPredefinedTags"]}


def linkwarden_tagging(args):
    _args(args, ())
    return _tagging(_linkwarden("users/me")["response"])


def linkwarden_tagging_update(args):
    _args(args, (), ("method", "predefined_tags"))
    need(args, "Nothing to change")
    changes = {}
    if "method" in args:
        need(args["method"] in TAGGING_METHODS, f"method must be one of: {', '.join(TAGGING_METHODS)}")
        changes["aiTaggingMethod"] = args["method"].upper()
    if "predefined_tags" in args:
        names = args["predefined_tags"]
        need(isinstance(names, list) and len(names) <= 20, "predefined_tags must be a list of at most 20 names")
        # Linkwarden's own limit for these, shorter than for other tags.
        tags = [_text(name, "predefined_tags", 20).strip() for name in names]
        changes["aiPredefinedTags"] = list(dict.fromkeys(tags))
    user = _linkwarden("users/me")["response"]
    after = {**user, **changes}
    need(after["aiTaggingMethod"] != "PREDEFINED" or after["aiPredefinedTags"],
         "The predefined method needs at least one predefined tag")
    # This endpoint also changes the username, email and password. It requires the
    # username, and keeps whatever else is left out.
    body = {"username": user["username"], **changes}
    updated = _linkwarden(f"users/{user['id']}", method="PUT", data=body)["response"]
    return {"before": _tagging(user), "after": _tagging(updated)}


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
    "linkwarden_read": linkwarden_read,
    "linkwarden_tags": linkwarden_tags,
    "linkwarden_collections": linkwarden_collections,
    "linkwarden_save": linkwarden_save,
    "linkwarden_update": linkwarden_update,
    "linkwarden_delete": linkwarden_delete,
    "linkwarden_archive": linkwarden_archive,
    "linkwarden_tag_rename": linkwarden_tag_rename,
    "linkwarden_tags_merge": linkwarden_tags_merge,
    "linkwarden_tags_delete": linkwarden_tags_delete,
    "linkwarden_collection_create": linkwarden_collection_create,
    "linkwarden_collection_update": linkwarden_collection_update,
    "linkwarden_collection_delete": linkwarden_collection_delete,
    "linkwarden_tagging": linkwarden_tagging,
    "linkwarden_tagging_update": linkwarden_tagging_update,
}
