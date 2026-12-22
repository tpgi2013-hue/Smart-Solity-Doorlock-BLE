"""One-time Smart Solity account lookup for the setup flow.

The BLE link needs the lock's ``regDeviceAppKey``, which the Smart Solity
cloud hands to the lock owner's (master) account. The setup flow logs in once,
reads the account's door locks and their app keys, and forgets the password:
everything after setup is local Bluetooth only.

Same API as the cloud integration (Smart-Solity-Doorlock-Cloud): POST
/api_v2/login → ``token`` + ``tokenPwd``; GET /api_v2/myDevice → the account's
locks. ``lang`` must be the numeric ``"0"``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://www.smartsolity.com"
# Own session id, apart from the phone app ("ha-solity" is the cloud integration's).
PHONE_TOKEN = "ha-solity-ble"
TIMEOUT = aiohttp.ClientTimeout(total=15)

APP_KEY_FIELD = "regDeviceAppKey"


class SolityCloudError(Exception):
    """Could not reach the Smart Solity server or read its reply."""


class SolityCloudAuthError(SolityCloudError):
    """Wrong e-mail or password."""


@dataclass(frozen=True)
class CloudLock:
    """A door lock on the account."""

    device_id: str
    name: str
    app_key: str | None  # None: the account is not the lock's owner (member)
    raw: dict[str, Any]

    def mentions_mac(self, mac: str) -> bool:
        """True if any value of this lock's record carries the BLE address."""
        want = mac.replace(":", "").lower()
        return want in _flat_hex(self.raw)


def hash_password(password: str) -> str:
    """Return base64(sha256(password)) — the app's ``hashedPwd``."""
    return base64.b64encode(hashlib.sha256(password.encode()).digest()).decode()


def _flat_hex(value: Any) -> str:
    """Every string in a nested value, lowercased, separators removed."""
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            out.append(re.sub(r"[^0-9a-f]", "", v.lower()))

    walk(value)
    return " ".join(out)


def _find_key(value: Any, field: str) -> Any:
    """First value stored under ``field`` anywhere in a nested dict/list."""
    if isinstance(value, dict):
        if value.get(field):
            return value[field]
        for v in value.values():
            found = _find_key(v, field)
            if found:
                return found
    elif isinstance(value, list):
        for v in value:
            found = _find_key(v, field)
            if found:
                return found
    return None


def parse_locks(contents: dict[str, Any]) -> list[CloudLock]:
    """The account's locks from a /api_v2/myDevice ``contents`` object."""
    locks: list[CloudLock] = []
    seen: set[str] = set()
    for value in contents.values():
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict) or not item.get("myDeviceId"):
                continue
            device_id = str(item["myDeviceId"])
            if device_id in seen:
                continue
            seen.add(device_id)
            key = _find_key(item, APP_KEY_FIELD)
            locks.append(
                CloudLock(
                    device_id=device_id,
                    name=str(item.get("myDeviceNickName") or device_id),
                    app_key=key if isinstance(key, str) and key else None,
                    raw=item,
                )
            )
    return locks


async def async_fetch_locks(
    session: aiohttp.ClientSession, email: str, password: str
) -> list[CloudLock]:
    """Log in once and return the account's door locks with their app keys."""

    async def call(method: str, path: str, body: dict | None, headers: dict) -> dict:
        try:
            async with session.request(
                method, f"{BASE_URL}{path}", json=body, headers=headers, timeout=TIMEOUT
            ) as resp:
                status, text = resp.status, await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise SolityCloudError(f"connection error: {err!r}") from err
        if status in (401, 403):
            raise SolityCloudAuthError(f"HTTP {status}")
        if status >= 400:
            raise SolityCloudError(f"HTTP {status}")
        try:
            return json.loads(text)
        except ValueError as err:
            raise SolityCloudError(f"bad response ({status})") from err

    plain = {"Content-Type": "application/json"}
    data = await call(
        "POST",
        "/api_v2/login",
        {
            "emailId": email.strip(),
            "hashedPwd": hash_password(password),
            "phoneToken": PHONE_TOKEN,
            "appSource": "0",
            "lang": "0",
        },
        plain,
    )
    contents = data.get("contents") or {}
    if contents.get("loginResult") != 0 or not contents.get("token"):
        raise SolityCloudAuthError(
            contents.get("loginMessage") or f"loginResult={contents.get('loginResult')}"
        )
    headers = {**plain, "Authorization": contents["token"]}
    if contents.get("tokenPwd"):
        headers["AuthorizationPwd"] = contents["tokenPwd"]

    data = await call("GET", "/api_v2/myDevice", None, headers)
    locks = parse_locks(data.get("contents") or {})
    _LOGGER.debug(
        "Solity account: %d lock(s), app key on %d; record fields: %s",
        len(locks),
        sum(1 for lock in locks if lock.app_key),
        sorted({k for lock in locks for k in lock.raw}),
    )
    return locks
