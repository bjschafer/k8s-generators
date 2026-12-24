"""Merge the settings git owns into qBittorrent.conf before qBittorrent starts.

qBittorrent rewrites this file itself, so it can't be mounted from a ConfigMap.
Keys listed here are reset on every pod start; everything else is left as the
web UI last saved it. Runs as an init container, so a failure here keeps
qBittorrent from starting without its interface binding.
"""

import base64
import configparser
import hashlib
import os
from pathlib import Path

CONF = Path("/config/qBittorrent/qBittorrent.conf")


def pbkdf2(password: str) -> str:
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100_000)
    return f"{base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()}"


MANAGED = {
    "BitTorrent": {
        # Second leak barrier behind gluetun's firewall: no tunnel, no sockets.
        r"Session\Interface": "tun0",
        r"Session\InterfaceName": "tun0",
        # KiB/s. 5 Mbit/s of the ~30 that Starlink gives us, overhead included.
        r"Session\GlobalUPSpeedLimit": "610",
        r"Session\IncludeOverheadInLimits": "true",
        r"Session\MaxConnections": "200",
        r"Session\MaxConnectionsPerTorrent": "60",
        r"Session\MaxUploads": "12",
        r"Session\MaxUploadsPerTorrent": "4",
        # Whichever comes first. The *arrs remove a torrent once it has been
        # imported and has stopped, so the action has to stay Stop.
        r"Session\GlobalMaxRatio": "1",
        r"Session\GlobalMaxSeedingMinutes": str(7 * 24 * 60),
        r"Session\ShareLimitAction": "Stop",
        r"Session\DefaultSavePath": "/downloads/torrents",
        r"Session\TempPath": "/downloads/torrents/incomplete",
        r"Session\TempPathEnabled": "true",
        # Automatic management files each torrent under its category.
        r"Session\DisableAutoTMMByDefault": "false",
        r"Session\LSDEnabled": "false",
    },
    "LegalNotice": {"Accepted": "true"},
    "Network": {"PortForwardingEnabled": "false"},
    "Preferences": {
        r"WebUI\Username": "admin",
        r"WebUI\Password_PBKDF2": f'"@ByteArray({pbkdf2(os.environ["WEBUI_PASSWORD"])})"',
        r"WebUI\LocalHostAuth": "true",
        r"WebUI\AuthSubnetWhitelistEnabled": "false",
        r"WebUI\UseUPnP": "false",
    },
}

conf = configparser.RawConfigParser(delimiters=("=",), strict=False)
conf.optionxform = str  # keys are case-sensitive
conf.read(CONF, encoding="utf-8")
for section, values in MANAGED.items():
    if not conf.has_section(section):
        conf.add_section(section)
    for key, value in values.items():
        conf.set(section, key, value)

CONF.parent.mkdir(parents=True, exist_ok=True)
tmp = CONF.with_suffix(".tmp")
with tmp.open("w", encoding="utf-8") as f:
    conf.write(f, space_around_delimiters=False)
tmp.replace(CONF)
