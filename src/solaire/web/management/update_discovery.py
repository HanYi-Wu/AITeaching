"""Release metadata only: never download or execute code in the web process."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from urllib.parse import urlparse
from datetime import datetime, timezone
from typing import Annotated
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, Request

from solaire.exam_compiler import __version__
from solaire.web.auth_api import current_platform_user
from solaire.web.frontend_release import read_frontend_release
from solaire.web.management.update_sources import RELEASE_REPO, github_asset_metadata
from solaire.web.school_routes.common import _require_admin

router = APIRouter()
RELEASE_API = f"https://api.github.com/repos/{RELEASE_REPO}/releases/latest"


def installed_update_version() -> str:
    configured = os.environ.get("EH_FRONTEND_RELEASE_STORE", "")
    frontend = read_frontend_release(Path(configured)) if configured else None
    if frontend:
        try:
            return max(frontend[2], __version__, key=lambda version: tuple(map(int, version.split("."))))
        except ValueError:
            return __version__
    return __version__


class ReleaseDiscovery:
    def __init__(self):
        self.enabled = os.environ.get("EH_UPDATE_CHECK_ENABLED", "1") == "1"
        self.status = "pending" if self.enabled else "disabled"
        self.latest = None
        self.checked_at = None
        self.etag = None
        self.asset = None
        self.source = None
        self.reason = None
        self.retry_at = 0.0
        self.last_request = 0.0
        self.lock = asyncio.Lock()
        fallback = os.environ.get("EH_UPDATE_METADATA_URL", "").strip()
        self.fallback = fallback if urlparse(fallback).scheme == "https" else None

    def snapshot(self):
        installed = installed_update_version()
        status = self.status
        if self.latest and status in {"available", "current"}:
            status = "available" if tuple(map(int, self.latest.split("."))) > tuple(map(int, installed.split("."))) else "current"
        return dict(status=status, installed=installed, latest=self.latest,
                    checked_at=self.checked_at, reason=self.reason, source=self.source,
                    retry_at=datetime.fromtimestamp(self.retry_at, timezone.utc).isoformat() if self.retry_at > time.time() else None,
                    online_package_available=bool(status == "available" and self.asset))

    async def check(self):
        if self.lock.locked():
            return
        async with self.lock:
            self.last_request = time.time()
            try:
                async with asyncio.timeout(10):
                    if self.retry_at <= time.time():
                        await self._read(RELEASE_API)
                    if self.fallback and (self.status == "unreachable" or self.retry_at > time.time()):
                        await self._read(self.fallback)
            except TimeoutError:
                self.status, self.reason = "unreachable", "timeout"
            self.checked_at = datetime.now(timezone.utc).isoformat()

    async def _read(self, url):
        headers = {"Accept": "application/vnd.github+json"}
        source = "github" if url == RELEASE_API else "mirror"
        if self.etag and self.source == source:
            headers["If-None-Match"] = self.etag
        try:
            async with asyncio.timeout(5 if self.fallback else 10):
                async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False,
                                             proxy=os.environ.get("EH_UPDATE_PROXY_URL") or None) as client:
                    async with client.stream("GET", url, headers=headers) as response:
                        if source == "github" and (response.status_code == 429 or
                                (response.status_code == 403 and response.headers.get("X-RateLimit-Remaining") == "0")):
                            reset = response.headers.get("X-RateLimit-Reset", "")
                            wait = int(reset) - time.time() if reset.isdigit() and len(reset) < 12 else 3600
                            self.retry_at = time.time() + max(60, min(86400, wait))
                            self.status, self.reason = "unreachable", "rate_limit"
                            return
                        if response.status_code != 304:
                            response.raise_for_status()
                            body = bytearray()
                            async for chunk in response.aiter_bytes():
                                body.extend(chunk)
                                if len(body) > 512_000:
                                    raise ValueError("metadata too large")
                            release = json.loads(body)
                            if release.get("draft") or release.get("prerelease"):
                                raise ValueError("not a stable release")
                            tag = release["tag_name"]
                            if not re.fullmatch(r"v?[0-9]{1,8}(\.[0-9]{1,8}){2}", tag):
                                raise ValueError("invalid stable tag")
                            asset = github_asset_metadata(release, tag)
                            self.latest = tag.removeprefix("v")
                            self.asset = asset
                            self.etag = response.headers.get("ETag")
            if self.latest is None or (response.status_code == 304 and self.source != source):
                raise ValueError("missing cached metadata")
            version = lambda value: tuple(map(int, value.split(".")))
            self.status = "available" if version(self.latest) > version(installed_update_version()) else "current"
            self.source, self.reason = source, None
        except (TimeoutError, httpx.TimeoutException):
            self.status, self.reason = "unreachable", "timeout"
        except httpx.HTTPError:
            self.status, self.reason = "unreachable", "network"
        except (ValueError, TypeError, KeyError, AttributeError):
            self.status, self.reason = "unreachable", "metadata"

    async def run(self):
        while self.enabled:
            await self.check()
            delay = 86400 if self.status != "unreachable" else max(900, self.retry_at - time.time())
            await asyncio.sleep(delay)


@router.post("/admin/system/updates/check")
async def check_updates(request: Request, user: Annotated[dict, Depends(current_platform_user)]):
    _require_admin(user)
    discovery = request.app.state.release_discovery
    if discovery.enabled and time.time() - discovery.last_request >= 30:
        await discovery.check()
    return discovery.snapshot()


@router.get("/admin/system/updates")
def read_updates(request: Request, user: Annotated[dict, Depends(current_platform_user)]):
    _require_admin(user)
    return request.app.state.release_discovery.snapshot()
