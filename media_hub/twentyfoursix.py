from __future__ import annotations

import html as html_mod
import json
import re
from typing import Any

import aiohttp

BASE_URL = "https://24six.app"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class TwentyFourSixError(Exception):
    pass


class TwentyFourSixClient:
    """Async client for logging into 24six.app, browsing music, and resolving track streams."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._csrf: str = ""
        self._logged_in_email: str = ""

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            jar = aiohttp.CookieJar()
            timeout = aiohttp.ClientTimeout(total=25)
            self._session = aiohttp.ClientSession(
                cookie_jar=jar,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None
        self._csrf = ""
        self._logged_in_email = ""

    @property
    def is_logged_in(self) -> bool:
        return bool(self._logged_in_email and self._csrf)

    async def login(self, email: str, password: str) -> None:
        email = str(email or "").strip()
        password = str(password or "")
        if not email or not password:
            raise TwentyFourSixError("Enter both 24Six email and password.")

        # Reset session so stale cookies don't interfere with a fresh login.
        await self.close()
        session = await self._get_session()

        async with session.get(f"{BASE_URL}/login") as resp:
            login_html = await resp.text()
            if resp.status >= 400:
                raise TwentyFourSixError(f"24Six login page returned HTTP {resp.status}.")

        m = re.search(r'name="_token"\s+value="([^"]+)"', login_html)
        if not m:
            raise TwentyFourSixError("Could not find login CSRF token on 24Six.")
        form_token = m.group(1)

        form = {
            "_token": form_token,
            "email": email,
            "password": password,
            "remember": "on",
        }
        async with session.post(f"{BASE_URL}/login", data=form, allow_redirects=True) as resp:
            final_url = str(resp.url)
            body = await resp.text()
            if "/login" in final_url or resp.status >= 400:
                raise TwentyFourSixError("24Six login failed. Check your email and password.")

        csrf_match = re.search(r'name="csrf-token"\s+content="([^"]+)"', body)
        if not csrf_match:
            async with session.get(f"{BASE_URL}/app/music", allow_redirects=True) as resp:
                if "/login" in str(resp.url):
                    raise TwentyFourSixError("24Six login failed. Check your email and password.")
                body = await resp.text()
                csrf_match = re.search(r'name="csrf-token"\s+content="([^"]+)"', body)

        if not csrf_match:
            raise TwentyFourSixError("24Six login succeeded, but session token was missing.")

        self._csrf = csrf_match.group(1)
        self._logged_in_email = email

    async def ensure_logged_in(self, email: str, password: str) -> None:
        if not email or not password:
            raise TwentyFourSixError("Save your 24Six email and password first.")
        if self.is_logged_in and self._logged_in_email == email:
            return
        await self.login(email, password)

    @staticmethod
    def _extract_inertia_props(page_html: str) -> dict[str, Any]:
        m = re.search(r'data-page="([^"]+)"', page_html)
        if not m:
            raise TwentyFourSixError("Unexpected response format from 24Six.")
        page = json.loads(html_mod.unescape(m.group(1)))
        return page.get("props", {}) if isinstance(page, dict) else {}

    async def _fetch_props(self, path: str, email: str, password: str) -> dict[str, Any]:
        await self.ensure_logged_in(email, password)
        session = await self._get_session()
        url = f"{BASE_URL}{path}"
        for attempt in (1, 2):
            async with session.get(url, allow_redirects=True) as resp:
                final_url = str(resp.url)
                if "/login" in final_url:
                    if attempt == 1:
                        await self.login(email, password)
                        continue
                    raise TwentyFourSixError("24Six session expired; login failed.")
                if resp.status >= 400:
                    raise TwentyFourSixError(f"24Six returned HTTP {resp.status}.")
                body = await resp.text()
                csrf_match = re.search(r'name="csrf-token"\s+content="([^"]+)"', body)
                if csrf_match:
                    self._csrf = csrf_match.group(1)
                return self._extract_inertia_props(body)
        raise TwentyFourSixError("Failed to load 24Six page.")

    @staticmethod
    def _normalize_tile(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item.get("id"),
            "type": item.get("type") or "collection",
            "title": str(item.get("title") or item.get("name") or "Untitled"),
            "subtitle": str(item.get("subtitle") or ""),
            "img": str(item.get("img") or ""),
            "length": item.get("length"),
            "audio_format": str(item.get("audio_format") or "m4a"),
        }

    async def browse(self, email: str, password: str) -> dict[str, Any]:
        props = await self._fetch_props("/app/music", email, password)
        section_keys = [
            ("playlists", "24Six Playlists"),
            ("myPlaylists", "My Playlists"),
            ("releases", "New Releases"),
            ("trending", "Trending"),
            ("newAlbums", "New Albums"),
            ("newSingles", "New Singles"),
            ("by24Six", "By 24Six"),
        ]
        sections = []
        for key, default_title in section_keys:
            raw = props.get(key)
            if not isinstance(raw, dict):
                continue
            tiles = raw.get("tiles") or []
            if not isinstance(tiles, list) or not tiles:
                continue
            sections.append({
                "key": key,
                "title": default_title,
                "items": [self._normalize_tile(t) for t in tiles if isinstance(t, dict)],
            })
        return {"sections": sections}

    async def list_tracks(self, kind: str, item_id: int | str, email: str, password: str) -> dict[str, Any]:
        if kind not in ("playlist", "collection"):
            raise TwentyFourSixError("Unsupported 24Six item type.")
        props = await self._fetch_props(f"/app/music/{kind}/{item_id}", email, password)
        container = props.get(kind) or props.get("playlist") or props.get("collection") or {}
        if not isinstance(container, dict):
            raise TwentyFourSixError("Could not load 24Six track list.")
        contents = container.get("contents") or []
        tracks = [
            {
                "id": t.get("id"),
                "type": "content",
                "title": str(t.get("title") or "Untitled"),
                "subtitle": str(t.get("subtitle") or ""),
                "img": str(t.get("img") or container.get("img") or ""),
                "length": t.get("length") or 0,
                "audio_format": str(t.get("audio_format") or "m4a"),
                "unplayable": bool(t.get("unplayable", False)),
            }
            for t in contents
            if isinstance(t, dict) and t.get("id") and not t.get("unplayable", False)
        ]
        return {
            "id": container.get("id") or item_id,
            "type": kind,
            "title": str(container.get("title") or "24Six"),
            "subtitle": str(container.get("subtitle") or ""),
            "img": str(container.get("img") or ""),
            "tracks": tracks,
        }

    async def search(self, query: str, email: str, password: str) -> list[dict[str, Any]]:
        query = str(query or "").strip()
        if not query:
            return []
        await self.ensure_logged_in(email, password)
        session = await self._get_session()
        for attempt in (1, 2):
            headers = {
                "Content-Type": "application/json",
                "X-CSRF-TOKEN": self._csrf,
                "X-Requested-With": "XMLHttpRequest",
            }
            async with session.post(
                f"{BASE_URL}/app/music/search/quick",
                json={"q": query},
                headers=headers,
                allow_redirects=False,
            ) as resp:
                if resp.status in (302, 401, 419):
                    if attempt == 1:
                        await self.login(email, password)
                        continue
                    raise TwentyFourSixError("24Six session expired; please try again.")
                if resp.status >= 400:
                    raise TwentyFourSixError(f"24Six search failed (HTTP {resp.status}).")
                data = await resp.json(content_type=None)
                if not isinstance(data, list):
                    return []
                return [
                    {
                        "id": item.get("id"),
                        "type": str(item.get("type") or "content"),
                        "title": str(item.get("name") or item.get("title") or "Untitled"),
                        "subtitle": str(item.get("type") or "").title(),
                        "img": str(item.get("img") or ""),
                        "audio_format": "m4a",
                    }
                    for item in data
                    if isinstance(item, dict) and item.get("id")
                ]
        return []

    async def resolve_stream_url(
        self, content_id: int | str, email: str, password: str, audio_format: str = "m4a"
    ) -> str:
        await self.ensure_logged_in(email, password)
        session = await self._get_session()
        fmt = "m4a" if audio_format not in ("m4a", "mp3") else audio_format
        url = f"{BASE_URL}/app/content/{content_id}/play?format={fmt}"
        for attempt in (1, 2):
            async with session.get(url, allow_redirects=False) as resp:
                location = resp.headers.get("Location") or ""
                if resp.status in (301, 302, 303, 307, 308) and location:
                    if "/login" in location:
                        if attempt == 1:
                            await self.login(email, password)
                            continue
                        raise TwentyFourSixError("24Six login required to play this track.")
                    return location
                if resp.status in (401, 403, 419) and attempt == 1:
                    await self.login(email, password)
                    continue
                raise TwentyFourSixError(f"Could not get 24Six audio stream (HTTP {resp.status}).")
        raise TwentyFourSixError("Could not resolve 24Six stream URL.")
