import time
from threading import Thread
from typing import Any, Literal, NamedTuple

import xbmc
import xbmcgui
import xbmcplugin
from menu_items.episode import EpisodeItem
from menu_items.menu_item import MenuItem
from menu_items.movie import MovieItem
from services import scraper
from services.tmdb import Tmdb
from services.torbox import TorBox
from settings.settings import get_setting
from utils.logger import debug, err, warn
from utils.notifications import error
from utils.types import (
    EpisodeScrapePayload,
    MovieScrapePayload,
    PlayItem,
    ScrapePayload,
    ScrapeResult,
    Source,
)

_SCRAPE_TIMEOUT = 20
_POLL_INTERVAL = 500  # ms
_TB_DOWNLOAD_WAIT = 60  # seconds to wait for TorBox download
_TB_ERROR_STATES = {"error", "failed", "dead"}


_QUALITY_RANK = {
    "PREFERRED": 0,
    "4K": 1,
    "1080p": 2,
    "720p": 3,
    "SD": 4,
    "CAM": 5,
    "TELE": 5,
    "SYNC": 5,
}
_LANG_RANK = {
    "PREFERRED": 0,
    "EN": 1,
}


class ScrapeCancelled(Exception):
    """Raised when the user cancels the progress dialog while sources are still coming in."""


def _tb_ok() -> bool:
    return TorBox.is_enabled and TorBox.is_authenticated


class Player:
    progress: xbmcgui.DialogProgress

    def __init__(self):
        self.progress = xbmcgui.DialogProgress()

    def _sort_sources(
        self, sources: set[Source]) -> list[Source]:
        quality_pref = get_setting("playback.preferred_quality")
        return sorted(
            sources,
            key=lambda s: (
                0 if s.get("cached", "") else 1,
                -float(s.get("size", 0)),
                _QUALITY_RANK.get(
                    "PREFERRED"
                    if s.get("quality", "SD") == quality_pref
                    else s.get("quality", "SD"),
                    9,
                ),
                -int(s.get("seeders") or 0),
            ),
        )

    def _add_to_torbox(
        self,
        magnet: str,
        season: int | None = None,
        episode: int | None = None,
        is_cached: bool = False,
    ) -> str:
        try:
            result = TorBox.add(magnet, is_cached)
            debug(f"{result}", "add_magnet")
            if not result.get("success"):
                warn(f"TorBox add_magnet failed: {result}", "_add_to_torbox")
                warn(f"{magnet}", "_add_to_torbox")
                return ""

            data = result.get("data")
            if data is None:
                return ""

            torrent_id: int = data.get("torrent_id")
            if not torrent_id:
                return ""

            status_data: dict[str, Any] = {}
            deadline = time.monotonic() + _TB_DOWNLOAD_WAIT
            while time.monotonic() < deadline:
                xbmc.sleep(_POLL_INTERVAL)
                if self.progress.iscanceled():
                    self.progress.close()
                    return "Cancel"
                torrent_status = TorBox.get_torrent_status(torrent_id)
                debug(f"{torrent_status}", "wait_for_download")
                status_data = torrent_status.get("data", {})
                state: str = status_data.get("download_state", "")
                pct = int(float(status_data.get("progress", 0)) * 100)
                self.progress.update(pct, f"TorBox: {state}")
                if state in _TB_ERROR_STATES:
                    warn(f"TorBox error state: {state}", "_add_to_torbox")
                    return ""
                if state in ("cached", "completed", "uploading", "seeding"):
                    break
            else:
                warn("TorBox timed out", "_add_to_torbox")
                return ""

            files: list[dict[str, Any]] = status_data.get("files") or []
            target = TorBox.pick_video_file(files, season=season, episode=episode)
            if not target:
                warn("Target not found", "target")
                return ""

            file_id: int | None = target.get("id")
            if file_id is None:
                warn("FileId not found", "file_id")
                warn(f"{target}", "file_id")
                return ""

            dl_result = TorBox.request_download(torrent_id, file_id)
            if not dl_result.get("success"):
                warn(f"{dl_result.get('error')}", "dl_result")
                return ""
            url = dl_result.get("data", "")
            return url if isinstance(url, str) else ""

        except Exception as e:
            err(str(e), "_add_to_torbox")
            return ""

    def _tag_playing(
        self, item_type: str, tmdb_id: str, season: str, episode: str
    ) -> None:
        debug(
            f"type={item_type} id={tmdb_id} season={season} ep={episode}",
            "_tag_playing",
        )
        win = xbmcgui.Window(10000)
        win.setProperty("bacterio.type", item_type)
        win.setProperty("bacterio.tmdb_id", tmdb_id)
        win.setProperty("bacterio.season", season)
        win.setProperty("bacterio.episode", episode)


    def _build_play_item(
        self, item_type: str, tmdb_id: str, season: str, episode: str
    ) -> MenuItem:
        if item_type == "episode":
            show_details = Tmdb.tv_show_details(int(tmdb_id))
            season_details = Tmdb.tv_season(int(tmdb_id), int(season))
            return EpisodeItem(int(episode), season_details, show_details)
        else:
            details = Tmdb.movie_rich_details(int(tmdb_id))
            return MovieItem(details)

    def _build_payload(
        self, title: str, year: str, id: str, item_type: str, season: str, episode: str
    ) -> ScrapePayload:
        """Build the payload Magneto's providers expect for a scrape() call."""
        if item_type == "episode":
            return EpisodeScrapePayload(
                tvshowtitle=title,
                title=title,
                year=year,
                imdb=id,
                season=int(season),
                episode=int(episode),
                aliases=[],
            )
        return MovieScrapePayload(title=title, year=year, imdb=id, aliases=[])

    def get_sources(
        self,
        payload: ScrapePayload,
        timeout: int = _SCRAPE_TIMEOUT,
    ) -> list[Source]:
        use_tb = _tb_ok()
        if not use_tb:
            error("No debrid service configured. Add TorBox in Settings.")
            return []

        results: list[ScrapeResult] = []
        scrape_thread = Thread(
            target=lambda: scraper.scrape(payload, timeout, on_result=results.append),
            daemon=True,
        )
        scrape_thread.start()

        start = time.monotonic()
        while scrape_thread.is_alive():
            elapsed = time.monotonic() - start
            pct = min(int((elapsed / timeout) * 100), 99)
            self.progress.update(pct, f"Found {len(results)} sources…")
            if self.progress.iscanceled():
                raise ScrapeCancelled()
            xbmc.sleep(300)

        self.progress.update(100)

        sources = self._check_availability(results)
        return self._sort_sources(sources)

    def _check_availability(self, results: list[ScrapeResult]) -> set[Source]:
        hashes = list({s["hash"] for s in results})
        source_list: set[Source] = set()
        try:
            cached = TorBox.check_instant_availability(hashes)
            for result in results:
                source: Source = {
                    "provider": result.get("provider", ""),
                    "source": result.get("source", "torrent"),
                    "hash": result.get("hash"),
                    "url": result.get("url"),
                    "name": result.get("name"),
                    "quality": result.get("quality"),
                    "language": result.get("language"),
                    "seeders": result.get("seeders"),
                    "size": result.get("size"),
                    "debridonly": result.get("debridonly"),
                    "cached":  result.get("hash") in cached
                }
                source_list.add(source)

        except Exception as e:
            err(str(e), "_check_availability")

        return source_list

    def _select_source(
        self,
        sources: list[ScrapeResult],
        cached: set[str],
        title: str = "",
    ) -> ScrapeResult | None:
        labels: list[str] = []
        for s in sources:
            h = s.get("hash", "").lower()
            is_cached = h in cached
            tag = "[Cached] " if is_cached else ""
            package = s.get("package")
            if package == "show":
                tag += "[Show Pack] "
            elif package == "season":
                tag += "[Pack] "
            quality = s.get("quality", "?")
            size = s.get("size")
            size_str = f"  {size:.1f} GB"
            seeders = s.get("seeders")
            seed_str = f"  Seeders: {seeders}" if seeders and not is_cached else ""
            name = (s.get("name") or "")[:55]
            labels.append(f"{quality}{size_str}{seed_str}  {name} - {tag}")

        idx = xbmcgui.Dialog().select(f"Sources - {title}", list(labels))
        if idx < 0:
            return None
        return sources[idx]

    def scrape(
        self,
        item_type: str,
        tmdb_id: str,
        season: str = "",
        episode: str = "",
    ) -> PlayItem:
        item = self._build_play_item(item_type, tmdb_id, season, episode)
        tag = item.listItem.getVideoInfoTag()
        title = tag.getTitle()
        year = tag.getFirstAired()[:4]
        id = tag.getIMDBNumber()
        self.progress.create("Bacterio", f"Searching - {title}…")
        payload = self._build_payload(title, year, id, item_type, season, episode)
        sources = []
        try:
            sources = self.get_sources(payload)
        except ScrapeCancelled:
            error("Cancelled.")

        if not sources:
            error(f"No sources found for {title}.")

        play_item: PlayItem = {
            "sources": sources,
            "meta_data": {
                "item_type": item_type
            },
            "list_item": item.listItem
        }
        return play_item

    def play(
        self,
        item: PlayItem,
        handle: int,
    ):
        meta_data = item.get("meta_data")
        list_item = item.get("list_item")
        season = meta_data.get("season", "")
        episode = meta_data.get("episode", "")
        item_type = meta_data.get("item_type", "")
        tmdb_id = meta_data.get("tmdb_id", "")
        sources = item.get("sources")
        for i, src in enumerate(sources):
            self.progress.update(0, f"Trying source {i + 1}/{len(sources)}\n{src['name']}")
            magnet = src["url"]
            debug(str(src), "try_source")

            direct_url = self._add_to_torbox(
                magnet,
                season=season,
                episode=episode,
                is_cached=src["cached"],
            )
            if direct_url and direct_url != "Cancel":
                self._tag_playing(item_type, tmdb_id, season, episode)
                list_item.setPath(direct_url)
                list_item.setContentLookup(False)
                self.progress.update(100, "Success.\nOpening...")
                debug(direct_url, "play_url")
                xbmcplugin.setResolvedUrl(handle, True, list_item)
                self.progress.close()
            if direct_url == "Cancel":
                self.progress.close()
                error("Cancelled.")
            self.progress.close()

        error(f"All {len(sources)} sources failed.")

PlayerSvc = Player()
