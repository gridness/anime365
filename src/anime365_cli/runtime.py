# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Shared application runtime container wiring clients, SQLite store, and engines."""

from __future__ import annotations

import asyncio

from anime365_cli.anilist_client import AniListClient
from anime365_cli.anime365_client import Anime365Client
from anime365_cli.config import Settings
from anime365_cli.db import Store
from anime365_cli.resolver import IdResolver
from anime365_cli.subtitles import SubtitleEngine
from anime365_cli.sync_engine import SyncEngine
from anime365_cli.watchability import WatchabilityEngine


class AppContext:
    """Lazy-initialized runtime holding shared SQLite store and API engines."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        store: Store | None = None,
        a365: Anime365Client | None = None,
        anilist: AniListClient | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.store = store or Store(self.settings.db_path)
        self.a365 = a365 or Anime365Client(self.settings, store=self.store)
        self.anilist = anilist or AniListClient(self.settings, store=self.store)
        self.resolver = IdResolver(self.store, self.a365, self.anilist)
        self.subtitles = SubtitleEngine(self.settings, self.store, self.a365)
        self.sync_engine = SyncEngine(self.store, self.a365, self.anilist, self.resolver)
        self.watchability = WatchabilityEngine(
            self.settings,
            self.store,
            self.a365,
            self.anilist,
            self.resolver,
            self.subtitles,
        )
        self._init_lock = asyncio.Lock()
        self._ready = False

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._init_lock:
            if self._ready:
                return
            self.settings.ensure_dirs()
            await self.store.open()
            if hasattr(self.a365, "hydrate_mirror"):
                await self.a365.hydrate_mirror()
            if hasattr(self.anilist, "hydrate_state"):
                await self.anilist.hydrate_state()
            self._ready = True

    async def aclose(self) -> None:
        if hasattr(self.a365, "aclose"):
            await self.a365.aclose()
        if hasattr(self.anilist, "aclose"):
            await self.anilist.aclose()
        await self.store.close()
        self._ready = False
