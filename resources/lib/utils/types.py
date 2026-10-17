from enum import Enum
from typing import Callable, Protocol

from typing_extensions import Any, NotRequired, TypedDict
from xbmcgui import ListItem

from menu_items.menu_item import MenuItem


class ItemType(Enum):
    MOVIE = "movie"
    SHOW = "show"


class MovieScrapePayload(TypedDict):
    title: str
    year: str
    imdb: str
    aliases: list[str]


class EpisodeScrapePayload(TypedDict):
    tvshowtitle: str
    title: str
    year: str
    imdb: str
    season: int
    episode: int
    aliases: list[str]


ScrapePayload = MovieScrapePayload | EpisodeScrapePayload


class ScrapeResult(TypedDict):
    provider: str
    source: str
    hash: str
    url: str
    name: str
    quality: str
    language: str
    seeders: int
    size: float
    debridonly: bool
    # Only present on season/show-pack results:
    package: NotRequired[str]  # "season" | "show"
    episode_start: NotRequired[int]  # partial season pack range
    episode_end: NotRequired[int]
    last_season: NotRequired[int]  # show pack: last season included

class Source(ScrapeResult):
    cached: bool

class ScraperBackend(Protocol):
    def is_available(self) -> bool:
        ...

    def scrape(
        self,
        payload: ScrapePayload,
        timeout: int,
        on_result: Callable[[ScrapeResult], None] | None = None,
    ) -> list[ScrapeResult]:
        ...

class PlayItem(TypedDict):
    meta_data: dict[str, Any]
    list_item: ListItem
    sources: list[Source]
