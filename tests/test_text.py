import sqlite3
from pathlib import Path

from openpaper.text import (
    clean_database_abstracts,
    contains_source_markup,
    normalize_abstract_text,
)


def test_normalize_ieee_tex_markup() -> None:
    raw = (
        'near-term scales (<tex xmlns:mml="http://www.w3.org/1998/'
        'Math/MathML">$\\sim 30$</tex> logical qubits) and a speedup '
        'exceeding <tex>$50 \\times$</tex>.'
    )

    assert normalize_abstract_text(raw) == (
        "near-term scales ($\\sim 30$ logical qubits) and a speedup "
        "exceeding $50 \\times$."
    )


def test_normalize_semantic_markup_without_losing_literal_angles() -> None:
    raw = (
        "Use <b>strong</b> and <em>adaptive</em> models &amp; retain "
        "'<title>' tags, < object-predicate-object > forms, and "
        "$0 < p < 2$."
    )

    assert normalize_abstract_text(raw) == (
        "Use strong and adaptive models & retain '<title>' tags, "
        "< object-predicate-object > forms, and $0 < p < 2$."
    )


def test_inline_formula_prefers_latex_alternative() -> None:
    raw = (
        "regularized by <inline-formula>"
        '<tex-math notation="LaTeX">$\\ell _1$</tex-math>'
        "<alternatives><mml:math><mml:msub><mml:mi>ℓ</mml:mi>"
        "<mml:mn>1</mml:mn></mml:msub></mml:math>"
        '<inline-graphic xlink:href="formula.gif"/>'
        "</alternatives></inline-formula> norm."
    )

    assert normalize_abstract_text(raw) == (
        "regularized by $\\ell _1$ norm."
    )


def test_superscript_and_subscript_markup_are_readable() -> None:
    raw = "See result<sup>11</sup> with t<inf>ρ</inf> parties."

    assert normalize_abstract_text(raw) == (
        "See result¹¹ with t$_{ρ}$ parties."
    )


def test_normalize_extractor_controls_and_markdown() -> None:
    raw = (
        "We study quanti\x02fying **robust** and *adaptive* models. "
        "Code is available [here](https://example.org/project), with "
        "a mirror at [https://example.org](https://example.org/)."
    )

    assert normalize_abstract_text(raw) == (
        "We study quantifying robust and adaptive models. "
        "Code is available here (https://example.org/project), with "
        "a mirror at https://example.org."
    )
    assert contains_source_markup(raw)
    assert not contains_source_markup(normalize_abstract_text(raw))


def test_preserve_subreddit_paths_latex_and_blank_placeholders() -> None:
    raw = (
        "Posts from /r/Scams and /r/Sextortion use _____ and ***** "
        "as blanks; __Google Cloud Vision__ evaluates "
        "$\\nabla f \\rightarrow 0$."
    )

    assert normalize_abstract_text(raw) == (
        "Posts from /r/Scams and /r/Sextortion use _____ and ***** "
        "as blanks; Google Cloud Vision evaluates "
        "$\\nabla f \\rightarrow 0$."
    )


def test_clean_database_abstracts_is_idempotent(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        """
        CREATE TABLE papers (
            dblp_key TEXT PRIMARY KEY,
            abstract TEXT,
            abstract_status TEXT NOT NULL DEFAULT 'found'
        )
        """
    )
    raw = "A <em>fast</em> method with <tex>$2 \\times$</tex> speedup."
    connection.executemany(
        "INSERT INTO papers (dblp_key, abstract) VALUES (?, ?)",
        [
            ("conf/test/Raw", raw),
            ("conf/test/Clean", "Already clean."),
            ("conf/test/EmptyMarkup", "<jats:p />"),
        ],
    )
    connection.commit()
    connection.close()

    preview = clean_database_abstracts(database, dry_run=True)
    assert preview["updated"] == 2
    assert preview["source_markup_before"] == 2
    assert contains_source_markup(raw)

    applied = clean_database_abstracts(database)
    repeated = clean_database_abstracts(database)
    connection = sqlite3.connect(database)
    stored = dict(
        connection.execute(
            "SELECT dblp_key, abstract FROM papers"
        ).fetchall()
    )
    empty_status = connection.execute(
        """
        SELECT abstract_status
        FROM papers
        WHERE dblp_key = 'conf/test/EmptyMarkup'
        """
    ).fetchone()[0]
    connection.close()

    assert applied["updated"] == 2
    assert applied["source_markup_after"] == 0
    assert repeated["updated"] == 0
    assert stored["conf/test/Raw"] == (
        "A fast method with $2 \\times$ speedup."
    )
    assert stored["conf/test/EmptyMarkup"] is None
    assert empty_status == "no_abstract"
