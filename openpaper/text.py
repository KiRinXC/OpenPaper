from __future__ import annotations

import html
import re
import sqlite3
from pathlib import Path
from typing import Any


_INLINE_FORMULA_PATTERN = re.compile(
    r"<inline-formula\b[^>]*>(?P<body>.*?)</inline-formula\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_TEX_PATTERN = re.compile(
    r"<(?P<tag>tex|tex-math)\b[^>]*>"
    r"(?P<body>.*?)"
    r"</(?P=tag)\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_MATHML_PATTERN = re.compile(
    r"<mml:math\b[^>]*>(?P<body>.*?)</mml:math\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_SUPERSCRIPT_PATTERN = re.compile(
    r"<sup\b[^>]*>(?P<body>.*?)</sup\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_SUBSCRIPT_PATTERN = re.compile(
    r"<inf\b[^>]*>(?P<body>.*?)</inf\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_EMPTY_SOURCE_TAG_PATTERN = re.compile(
    r"<(?:jats:p|inline-graphic)\b[^>]*/\s*>",
    flags=re.IGNORECASE,
)
_KNOWN_SOURCE_TAG_PATTERN = re.compile(
    r"</?(?:"
    r"em|i|b|strong|p|jats:p|inline-formula|tex|tex-math|"
    r"alternatives|inline-graphic|mml:math|mml:msub|mml:mi|mml:mn"
    r")\b[^>]*>",
    flags=re.IGNORECASE,
)
_SOURCE_MARKUP_PATTERN = re.compile(
    r"</?(?:"
    r"em|i|b|strong|p|jats:p|inline-formula|tex|tex-math|"
    r"alternatives|inline-graphic|mml:math|mml:msub|mml:mi|mml:mn|"
    r"sup|inf"
    r")\b[^>]*>|"
    r"&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);",
    flags=re.IGNORECASE,
)
_CONTROL_CHARACTER_PATTERN = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
)
_MARKDOWN_LINK_PATTERN = re.compile(
    r"\[(?P<label>[^\]\r\n]+)\]"
    r"\((?P<url>https?://[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)\)",
    flags=re.IGNORECASE,
)
_MARKDOWN_STRONG_PATTERN = re.compile(
    r"\*\*(?P<body>(?=[^\s*])[^*\r\n]*?[^\s*])\*\*"
)
_MARKDOWN_UNDERSCORE_STRONG_PATTERN = re.compile(
    r"__(?P<body>(?=[^\s_])[^_\r\n]*?[^\s_])__"
)
_MARKDOWN_EMPHASIS_PATTERN = re.compile(
    r"(?<![\w$\\])"
    r"\*(?P<body>(?=[A-Za-z])[^*$\\\r\n]{0,198}[A-Za-z0-9])\*"
    r"(?![\w$])"
)
_WHITESPACE_PATTERN = re.compile(r"\s+")
_SPACE_BEFORE_PUNCTUATION_PATTERN = re.compile(r"\s+([,.;:!?])")
_SUPERSCRIPT_TRANSLATION = str.maketrans(
    "0123456789+-=()ni",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ",
)


class TextNormalizationError(RuntimeError):
    """Raised when stored publication text cannot be normalized."""


def normalize_abstract_text(value: str | None) -> str | None:
    """Convert provider-specific abstract markup into safe readable text."""
    if value is None:
        return None
    normalized = html.unescape(value)
    # PDF and proceedings extractors occasionally leave C0/C1 controls in
    # the middle of a word. Removing them rejoins the original word; replacing
    # them with spaces would turn "quanti\x02fying" into two words.
    normalized = _CONTROL_CHARACTER_PATTERN.sub("", normalized)
    normalized = _INLINE_FORMULA_PATTERN.sub(
        _replace_inline_formula,
        normalized,
    )
    normalized = _TEX_PATTERN.sub(_replace_tex, normalized)
    normalized = _SUPERSCRIPT_PATTERN.sub(
        _replace_superscript,
        normalized,
    )
    normalized = _SUBSCRIPT_PATTERN.sub(
        _replace_subscript,
        normalized,
    )
    normalized = _MATHML_PATTERN.sub(_replace_mathml, normalized)
    normalized = _EMPTY_SOURCE_TAG_PATTERN.sub(" ", normalized)
    normalized = _KNOWN_SOURCE_TAG_PATTERN.sub("", normalized)
    normalized = _MARKDOWN_LINK_PATTERN.sub(
        _replace_markdown_link,
        normalized,
    )
    normalized = _MARKDOWN_STRONG_PATTERN.sub(
        r"\g<body>",
        normalized,
    )
    normalized = _MARKDOWN_UNDERSCORE_STRONG_PATTERN.sub(
        r"\g<body>",
        normalized,
    )
    normalized = _MARKDOWN_EMPHASIS_PATTERN.sub(
        r"\g<body>",
        normalized,
    )
    normalized = _WHITESPACE_PATTERN.sub(" ", normalized).strip()
    normalized = _SPACE_BEFORE_PUNCTUATION_PATTERN.sub(
        r"\1",
        normalized,
    )
    return normalized or None


def contains_source_markup(value: str | None) -> bool:
    return bool(
        value
        and (
            _SOURCE_MARKUP_PATTERN.search(value)
            or _CONTROL_CHARACTER_PATTERN.search(value)
            or _MARKDOWN_LINK_PATTERN.search(value)
            or _MARKDOWN_STRONG_PATTERN.search(value)
            or _MARKDOWN_UNDERSCORE_STRONG_PATTERN.search(value)
            or _MARKDOWN_EMPHASIS_PATTERN.search(value)
        )
    )


def clean_database_abstracts(
    database_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not database_path.exists():
        raise TextNormalizationError(
            f"database does not exist: {database_path}"
        )
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        rows = connection.execute(
            """
            SELECT dblp_key, abstract
            FROM papers
            WHERE abstract IS NOT NULL
            ORDER BY dblp_key
            """
        ).fetchall()
        paper_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(papers)")
        }
        updates: list[tuple[str | None, str]] = []
        markup_before = 0
        markup_after = 0
        changed_keys: list[str] = []
        for dblp_key, abstract in rows:
            if contains_source_markup(abstract):
                markup_before += 1
            normalized = normalize_abstract_text(abstract)
            if contains_source_markup(normalized):
                markup_after += 1
            if normalized != abstract:
                updates.append((normalized, dblp_key))
                if len(changed_keys) < 20:
                    changed_keys.append(dblp_key)
        if updates and not dry_run:
            with connection:
                if "abstract_status" in paper_columns:
                    connection.executemany(
                        """
                        UPDATE papers
                        SET abstract = ?,
                            abstract_status = CASE
                                WHEN ? IS NULL THEN 'no_abstract'
                                ELSE abstract_status
                            END
                        WHERE dblp_key = ?
                        """,
                        [
                            (abstract, abstract, dblp_key)
                            for abstract, dblp_key in updates
                        ],
                    )
                else:
                    connection.executemany(
                        """
                        UPDATE papers
                        SET abstract = ?
                        WHERE dblp_key = ?
                        """,
                        updates,
                    )
        return {
            "database": database_path.as_posix(),
            "dry_run": dry_run,
            "scanned": len(rows),
            "updated": len(updates),
            "source_markup_before": markup_before,
            "source_markup_after": markup_after,
            "sample_changed_keys": changed_keys,
        }
    except sqlite3.Error as exc:
        raise TextNormalizationError(
            f"failed to normalize abstracts: {exc}"
        ) from exc
    finally:
        connection.close()


def _replace_inline_formula(match: re.Match[str]) -> str:
    body = match.group("body")
    tex = _TEX_PATTERN.search(body)
    if tex is not None:
        return _normalize_math(tex.group("body"))
    mathml = _MATHML_PATTERN.search(body)
    if mathml is not None:
        return _normalize_math(_strip_known_tags(mathml.group("body")))
    return _strip_known_tags(body)


def _replace_markdown_link(match: re.Match[str]) -> str:
    label = match.group("label").strip()
    url = match.group("url").strip()
    comparable_label = re.sub(r"^https?://", "", label).rstrip("/")
    comparable_url = re.sub(r"^https?://", "", url).rstrip("/")
    if comparable_label.casefold() == comparable_url.casefold():
        return label
    return f"{label} ({url})"


def _replace_tex(match: re.Match[str]) -> str:
    return _normalize_math(match.group("body"))


def _replace_mathml(match: re.Match[str]) -> str:
    return _normalize_math(_strip_known_tags(match.group("body")))


def _replace_superscript(match: re.Match[str]) -> str:
    body = _clean_fragment(match.group("body"))
    if not body:
        return ""
    translated = body.translate(_SUPERSCRIPT_TRANSLATION)
    if all(
        character in "0123456789+-=()ni"
        for character in body
    ):
        return translated
    return f"$^{{{body}}}$"


def _replace_subscript(match: re.Match[str]) -> str:
    body = _clean_fragment(match.group("body"))
    return f"$_{{{body}}}$" if body else ""


def _normalize_math(value: str) -> str:
    math = _clean_fragment(value)
    if not math:
        return ""
    if math.startswith("$$") and math.endswith("$$"):
        math = math[2:-2].strip()
    elif math.startswith("$") and math.endswith("$"):
        math = math[1:-1].strip()
    elif math.startswith(r"\(") and math.endswith(r"\)"):
        math = math[2:-2].strip()
    elif math.startswith(r"\[") and math.endswith(r"\]"):
        math = math[2:-2].strip()
    return f"${math}$" if math else ""


def _clean_fragment(value: str) -> str:
    return _WHITESPACE_PATTERN.sub(
        " ",
        _strip_known_tags(html.unescape(value)),
    ).strip()


def _strip_known_tags(value: str) -> str:
    value = _EMPTY_SOURCE_TAG_PATTERN.sub(" ", value)
    return _KNOWN_SOURCE_TAG_PATTERN.sub("", value)
