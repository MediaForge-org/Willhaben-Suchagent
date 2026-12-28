from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

import httpx

from agent.app.core.models import SearchCategory, SearchDefinition

MARKETPLACE_BASE_URL = "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz"
NEWEST_FIRST_SORT = "1"

_REGION_IDS = {
    "burgenland": "1",
    "karnten": "2",
    "niederosterreich": "3",
    "oberosterreich": "4",
    "salzburg": "5",
    "steiermark": "6",
    "tirol": "7",
    "vorarlberg": "8",
    "wien": "900",
    "andere lander": "22000",
}

# All top-level categories; every SEO path was confirmed against the public site (2026-12-28).
SUPPORTED_MARKETPLACE_CATEGORIES = (
    ("Antiquitäten & Kunst", "antiquitaeten-kunst-6941"),
    ("Baby & Kind", "baby-kind-3928"),
    ("Beauty, Gesundheit & Wellness", "beauty-gesundheit-wellness-3076"),
    ("Boote, Yachten & Jetskis", "boote-yachten-jetskis-5007823"),
    ("Bücher, Filme & Musik", "buecher-filme-musik-387"),
    ("Computer & Software", "computer-software-5824"),
    ("Dienstleistungen", "dienstleistungen-537"),
    ("Freizeit, Instrumente & Kulinarik", "freizeit-instrumente-kulinarik-6462"),
    ("Games & Konsolen", "games-konsolen-2785"),
    ("Haus, Garten & Werkstatt", "haus-garten-werkstatt-3541"),
    ("Kameras, TV & Multimedia", "kameras-tv-multimedia-6808"),
    ("KFZ-Zubehör & Motorradteile", "kfz-zubehoer-motorradteile-6142"),
    ("Mode & Accessoires", "mode-accessoires-3275"),
    ("Smartphones & Telefonie", "smartphones-telefonie-2691"),
    ("Spielen & Spielzeug", "spielen-spielzeug-5136"),
    ("Sport & Sportgeräte", "sport-sportgeraete-4390"),
    ("Tiere & Tierbedarf", "tiere-tierbedarf-4915"),
    ("Uhren & Schmuck", "uhren-schmuck-2409"),
    ("Wohnen, Haushalt & Gastronomie", "wohnen-haushalt-gastronomie-5387"),
)
_CATEGORY_SEGMENT_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Single-segment subcategory links such as "smartphones-handys-2722" end in the category ID.
_CATEGORY_ID_SEGMENT_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]+$")


SUPPORTED_MARKETPLACE_LOCATIONS = (
    "Burgenland",
    "Kärnten",
    "Niederösterreich",
    "Oberösterreich",
    "Salzburg",
    "Steiermark",
    "Tirol",
    "Vorarlberg",
    "Wien",
)


def _normalized_key(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value).strip().casefold())
    return "".join(character for character in text if not unicodedata.combining(character))


def _category_aliases(label: str, path: str) -> set[str]:
    """Accepted spellings: ID, SEO slug without ID, and the display name."""

    slug, category_id = path.rsplit("-", 1)
    name = _normalized_key(label)
    return {
        category_id,
        slug,
        slug.replace("ae", "a").replace("oe", "o").replace("ue", "u"),
        name,
        name.replace(", ", " / ").replace(" & ", " / "),
    }


_CATEGORY_PATHS = {
    alias: path
    for label, path in SUPPORTED_MARKETPLACE_CATEGORIES
    for alias in _category_aliases(label, path)
}


_AREA_ID_TO_LOCATION = {
    _REGION_IDS[_normalized_key(name)]: name for name in SUPPORTED_MARKETPLACE_LOCATIONS
}


def region_name_for_area_id(area_id: str) -> str | None:
    """Reverse-lookup a Willhaben ``areaId`` back to the canonical display name."""

    return _AREA_ID_TO_LOCATION.get(area_id.strip())


class UnsupportedMarketplaceSearch(ValueError):
    """A SearchDefinition contains a filter not supported by the public builder."""


@dataclass(frozen=True, slots=True)
class MarketplaceSearchRequest:
    url: httpx.URL


class MarketplaceSearchBuilder:
    """Build one deterministic public Marketplace page request."""

    def build(self, search: SearchDefinition) -> MarketplaceSearchRequest:
        if search.category is not SearchCategory.MARKETPLACE:
            raise UnsupportedMarketplaceSearch("Only marketplace searches are supported")

        path = MARKETPLACE_BASE_URL
        category = search.category_filters.get("marketplace_category")
        unsupported = set(search.category_filters) - {
            "marketplace_category",
            "marketplace_category_label",
        }
        if unsupported:
            names = ", ".join(sorted(unsupported))
            raise UnsupportedMarketplaceSearch(f"Unsupported Marketplace filters: {names}")
        if category is not None:
            path = f"{path}/{self._category_path(category)}"

        parameters: list[tuple[str, str]] = []
        query = search.query.strip()
        if query:
            parameters.append(("keyword", query))
        if search.price_min is not None:
            parameters.append(("PRICE_FROM", self._decimal_parameter(search.price_min)))
        if search.price_max is not None:
            parameters.append(("PRICE_TO", self._decimal_parameter(search.price_max)))
        if search.location:
            parameters.append(("areaId", self._region_id(search.location)))

        # The captured public state identifies sort=1 as published.descending / Aktualität.
        parameters.append(("sort", NEWEST_FIRST_SORT))
        return MarketplaceSearchRequest(url=httpx.URL(path, params=parameters))

    @staticmethod
    def _decimal_parameter(value: Decimal) -> str:
        normalized = format(value, "f")
        if "." in normalized:
            normalized = normalized.rstrip("0").rstrip(".")
        return normalized

    def _region_id(self, location: str) -> str:
        key = _normalized_key(location)
        if key in _REGION_IDS:
            return _REGION_IDS[key]
        if location.strip() in _REGION_IDS.values():
            return location.strip()
        raise UnsupportedMarketplaceSearch(
            "Marketplace location must be an Austrian Bundesland, Wien, or a documented areaId"
        )

    def _category_path(self, category: object) -> str:
        key = _normalized_key(category)
        path = _CATEGORY_PATHS.get(key)
        if path is not None:
            return path
        raw = str(category).strip().casefold()
        if raw in _CATEGORY_PATHS.values():
            return raw
        # Subcategory paths come from real Willhaben URLs (see search_url_import.py). Willhaben
        # ignores unknown IDs, so the parser additionally checks that the filter was applied.
        if self.is_category_path(raw):
            return raw
        raise UnsupportedMarketplaceSearch(
            "marketplace_category must be a supported name, ID, or SEO category segment"
        )

    @staticmethod
    def is_category_path(value: str) -> bool:
        segments = value.split("/")
        if len(segments) == 1:
            return _CATEGORY_ID_SEGMENT_RE.match(value) is not None
        return all(_CATEGORY_SEGMENT_RE.match(segment) for segment in segments)
