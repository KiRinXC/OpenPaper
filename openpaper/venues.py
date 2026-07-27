from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Iterable


DBLP_BASE_URL = "https://dblp.org"
SUPPORTED_AREAS = frozenset({"ai", "security", "architecture"})
SUPPORTED_TIERS = frozenset({"core", "extended"})
SUPPORTED_PUBLICATION_TYPES = frozenset({"conference", "journal"})
SUPPORTED_STREAM_TYPES = frozenset({"conf", "journals"})
DBLP_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class ConfigError(ValueError):
    """Raised when the venue configuration is invalid."""


def canonicalize_venue_acronym(
    value: str,
    choices: Iterable[str],
) -> str | None:
    """Return the configured spelling for a case-insensitive acronym."""
    normalized = value.strip().casefold()
    if not normalized:
        return None
    return next(
        (
            choice
            for choice in choices
            if choice.casefold() == normalized
        ),
        None,
    )


@dataclass(frozen=True)
class Venue:
    acronym: str
    name: str
    area: str
    tier: str
    dblp_slug: str
    main_toc_patterns: tuple[str, ...] = ()
    publication_type: str = "conference"
    dblp_stream_type: str = "conf"

    @classmethod
    def from_dict(cls, value: Any, position: int) -> "Venue":
        if not isinstance(value, dict):
            raise ConfigError(f"venues[{position}] must be a JSON object")

        required = ("acronym", "name", "area", "tier", "dblp_slug")
        missing = [field for field in required if field not in value]
        if missing:
            raise ConfigError(
                f"venues[{position}] is missing fields: {', '.join(missing)}"
            )

        venue = cls(
            acronym=_required_text(value["acronym"], f"venues[{position}].acronym"),
            name=_required_text(value["name"], f"venues[{position}].name"),
            area=_required_text(value["area"], f"venues[{position}].area"),
            tier=_required_text(value["tier"], f"venues[{position}].tier"),
            dblp_slug=_required_text(
                value["dblp_slug"], f"venues[{position}].dblp_slug"
            ),
            main_toc_patterns=_text_list(
                value.get("main_toc_patterns", []),
                f"venues[{position}].main_toc_patterns",
            ),
            publication_type=_required_text(
                value.get("publication_type", "conference"),
                f"venues[{position}].publication_type",
            ),
            dblp_stream_type=_required_text(
                value.get("dblp_stream_type", "conf"),
                f"venues[{position}].dblp_stream_type",
            ),
        )
        venue.validate(position)
        return venue

    def validate(self, position: int) -> None:
        if self.area not in SUPPORTED_AREAS:
            choices = ", ".join(sorted(SUPPORTED_AREAS))
            raise ConfigError(
                f"venues[{position}].area must be one of: {choices}"
            )
        if self.tier not in SUPPORTED_TIERS:
            choices = ", ".join(sorted(SUPPORTED_TIERS))
            raise ConfigError(
                f"venues[{position}].tier must be one of: {choices}"
            )
        if not DBLP_SLUG_PATTERN.fullmatch(self.dblp_slug):
            raise ConfigError(
                f"venues[{position}].dblp_slug has an invalid value: "
                f"{self.dblp_slug!r}"
            )
        if self.publication_type not in SUPPORTED_PUBLICATION_TYPES:
            choices = ", ".join(sorted(SUPPORTED_PUBLICATION_TYPES))
            raise ConfigError(
                f"venues[{position}].publication_type must be one of: "
                f"{choices}"
            )
        if self.dblp_stream_type not in SUPPORTED_STREAM_TYPES:
            choices = ", ".join(sorted(SUPPORTED_STREAM_TYPES))
            raise ConfigError(
                f"venues[{position}].dblp_stream_type must be one of: "
                f"{choices}"
            )
        expected_stream = (
            "journals"
            if self.publication_type == "journal"
            else "conf"
        )
        if self.dblp_stream_type != expected_stream:
            raise ConfigError(
                f"venues[{position}].dblp_stream_type must be "
                f"{expected_stream!r} for {self.publication_type}"
            )
        for pattern in self.main_toc_patterns:
            if "{year}" not in pattern:
                raise ConfigError(
                    f"venues[{position}].main_toc_patterns entries "
                    "must contain {year}"
                )

    def is_in_scope(self, toc_url: str | None, year: int) -> bool:
        if not self.main_toc_patterns:
            return True
        if not toc_url:
            return False
        return any(
            fnmatchcase(toc_url, pattern.format(year=year))
            for pattern in self.main_toc_patterns
        )

    def to_link_record(self) -> dict[str, Any]:
        stream_key = (
            f"streams/{self.dblp_stream_type}/{self.dblp_slug}"
        )
        index_group = (
            "journals"
            if self.publication_type == "journal"
            else "conf"
        )
        return {
            "acronym": self.acronym,
            "name": self.name,
            "area": self.area,
            "tier": self.tier,
            "publication_type": self.publication_type,
            "dblp_slug": self.dblp_slug,
            "dblp_stream_type": self.dblp_stream_type,
            "dblp_stream_key": stream_key,
            "dblp_stream_url": f"{DBLP_BASE_URL}/{stream_key}",
            "dblp_index_url": (
                f"{DBLP_BASE_URL}/db/{index_group}/"
                f"{self.dblp_slug}/index.html"
            ),
            "main_toc_patterns": list(self.main_toc_patterns),
        }


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a non-empty string")
    return value.strip()


def _text_list(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{field} must be an array")
    result = []
    for position, item in enumerate(value):
        result.append(_required_text(item, f"{field}[{position}]"))
    return tuple(result)


def load_venue_config(path: Path) -> tuple[int, list[Venue]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"venue config does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"invalid JSON in {path}: line {exc.lineno}, column {exc.colno}"
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigError("venue config root must be a JSON object")

    schema_version = raw.get("schema_version")
    if schema_version not in {1, 2}:
        raise ConfigError(
            f"unsupported schema_version {schema_version!r}; expected 1 or 2"
        )

    raw_venues = raw.get("venues")
    if not isinstance(raw_venues, list) or not raw_venues:
        raise ConfigError("venues must be a non-empty JSON array")

    venues = [
        Venue.from_dict(raw_venue, position)
        for position, raw_venue in enumerate(raw_venues)
    ]
    _validate_unique(venues, "acronym")
    _validate_unique(venues, "dblp_slug")
    return schema_version, venues


def _validate_unique(venues: list[Venue], field: str) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for venue in venues:
        value = getattr(venue, field).casefold()
        if value in seen:
            duplicates.add(getattr(venue, field))
        seen.add(value)

    if duplicates:
        values = ", ".join(sorted(duplicates))
        raise ConfigError(f"duplicate venue {field} values: {values}")


def build_dblp_venue_links(config_path: Path) -> dict[str, Any]:
    schema_version, venues = load_venue_config(config_path)
    return {
        "schema_version": schema_version,
        "source_config": config_path.as_posix(),
        "venues": [venue.to_link_record() for venue in venues],
    }


def generate_dblp_venue_links(
    config_path: Path,
    output_path: Path,
) -> dict[str, Any]:
    result = build_dblp_venue_links(config_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    serialized = json.dumps(
        result,
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(serialized)
            temporary_path = temporary.name
        os.replace(temporary_path, output_path)
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)

    return result
