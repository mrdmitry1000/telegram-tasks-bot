"""Проверка публичного релиза, из которого можно обновить текущий образ."""

import re

import aiohttp

REPOSITORY = "https://github.com/mrdmitry1000/telegram-tasks-bot"
API = "https://api.github.com/repos/mrdmitry1000/telegram-tasks-bot"
ARCHIVES = {"tasks-bot-install-amd64.tar.gz", "tasks-bot-install-arm64.tar.gz"}


async def _get(session: aiohttp.ClientSession, path: str) -> dict:
    async with session.get(API + path) as response:
        payload = await response.json()
        if not isinstance(payload, dict):
            raise ValueError("Ожидался JSON-объект от GitHub")
        return payload


async def newer_release(revision: str) -> str | None:
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        return None
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10),
        raise_for_status=True,
        headers={"Accept": "application/vnd.github+json"},
    ) as session:
        release = await _get(session, "/releases/latest")
        tag = release.get("tag_name")
        if not isinstance(tag, str) or not re.fullmatch(r"docker-[a-f0-9]{12}", tag):
            return None
        if tag == f"docker-{revision[:12]}" or release.get("draft") or release.get("prerelease"):
            return None
        names = {asset.get("name") for asset in release.get("assets", [])
                 if isinstance(asset, dict) and asset.get("state") == "uploaded"}
        if not ARCHIVES <= names:
            return None
        comparison = await _get(session, f"/compare/{revision}...{tag}?per_page=1")
        return tag if comparison.get("status") == "ahead" else None
