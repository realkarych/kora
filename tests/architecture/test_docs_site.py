import json
from html import escape
from pathlib import Path

import pytest

from scripts.ci.check_docs import (
    Page,
    check_article,
    check_docs,
    check_examples,
    check_links,
    check_search,
)

CATALOG = Path("docs/src/content/i18n/ru.json")


def page_with_links(directory: Path, markup: str) -> Page:
    source = directory / "index.html"
    source.write_text(markup, encoding="utf-8")
    return Page(source)


def search_page(directory: Path, labels: dict[str, str]) -> Page:
    data = escape(json.dumps(labels, ensure_ascii=False))
    return page_with_links(
        directory,
        f'<html lang="ru"><site-search data-translations="{data}">'
        "</site-search></html>",
    )


def search_labels() -> dict[str, str]:
    messages: dict[str, str] = json.loads(CATALOG.read_text(encoding="utf-8"))
    return {key.removeprefix("pagefind."): text for key, text in messages.items()}


def test_duplicate_bookmark_and_heading_ids_are_rejected(tmp_path: Path) -> None:
    source = tmp_path / "index.html"
    source.write_text(
        '<span id="sample"></span><h2 id="sample">Sample</h2>', encoding="utf-8"
    )

    with pytest.raises(ValueError, match="duplicate id: sample") as error:
        Page(source)

    assert str(source) in str(error.value)


def test_article_links_to_its_translation_and_copies_the_source(tmp_path: Path) -> None:
    page = page_with_links(
        tmp_path,
        '<a href="/kora/graphs/" hreflang="en">English</a>'
        '<button data-code="a &amp; b\x7f  c">Copy</button>',
    )

    check_article("ru/graphs/", page, ["a & b\n  c"])

    assert page.translations == {("en", "/kora/graphs/")}
    assert page.examples == ["a & b\n  c"]


@pytest.mark.parametrize(
    ("target", "source", "error"),
    [
        ("/kora/ru/", "kora up", "language switch"),
        ("/kora/ru/graphs/", "ko ra up", "copy"),
    ],
)
def test_article_rejects_wrong_translation_or_copy_text(
    tmp_path: Path, target: str, source: str, error: str
) -> None:
    page = page_with_links(
        tmp_path,
        '<link rel="alternate" hreflang="ru" href="/kora/ru/graphs/">'
        f'<a hreflang="ru" href="{target}">Русский</a>'
        f'<button data-code="{source}">Copy</button>',
    )

    with pytest.raises(ValueError, match=error):
        check_article("graphs/", page, ["kora up"])


def test_search_labels_reach_the_russian_guide(tmp_path: Path) -> None:
    english = page_with_links(tmp_path, '<html lang="en"><site-search></site-search>')
    russian = search_page(tmp_path, {**search_labels(), "placeholder": "Поиск"})

    check_search(CATALOG, {"install/": english, "ru/install/": russian})

    assert russian.search["clear_search"] == "Очистить"
    assert "[COUNT]" in russian.search["many_results"]


@pytest.mark.parametrize("fallback", [None, "[COUNT] results for [SEARCH_TERM]"])
def test_search_rejects_missing_or_english_counts(
    tmp_path: Path, fallback: str | None
) -> None:
    labels = search_labels()
    labels.pop("many_results")
    if fallback is not None:
        labels["many_results"] = fallback
    translation = search_page(tmp_path, labels)

    with pytest.raises(ValueError, match="ru/install/.*Russian search messages"):
        check_search(CATALOG, {"ru/install/": translation})


def test_search_rejects_an_empty_catalog(tmp_path: Path) -> None:
    catalog = tmp_path / "ru.json"
    catalog.write_text("{}", encoding="utf-8")
    translation = search_page(tmp_path, {"placeholder": "Поиск"})

    with pytest.raises(ValueError, match="Incomplete Russian search messages"):
        check_search(catalog, {"ru/": translation})


@pytest.mark.parametrize("symlink", [False, True])
def test_docs_cannot_supply_apt_content(tmp_path: Path, symlink: bool) -> None:
    reserved = tmp_path / "dist/apt"
    reserved.parent.mkdir()
    if symlink:
        reserved.symlink_to("missing")
    else:
        reserved.mkdir()

    with pytest.raises(ValueError, match="/apt/"):
        check_docs(tmp_path)


def test_site_resolves_local_documents_anchors_and_screenshots(tmp_path: Path) -> None:
    home = page_with_links(tmp_path, '<a href="./guide/">Guide</a>')
    guide = page_with_links(
        tmp_path,
        '<a href="../">Home</a><a href="#%D0%B0">Link</a>'
        '<h2 id="а">Heading</h2><img src="/kora/shot.png">'
        '<script src="/kora/script.js"></script>',
    )
    (tmp_path / "shot.png").touch()
    (tmp_path / "script.js").touch()

    check_links(tmp_path, {"ru/": home, "ru/guide/": guide})

    assert home.links == {"./guide/"}
    assert guide.ids == {"а"}


@pytest.mark.parametrize(
    "markup",
    [
        '<a href="/install/">Missing project prefix</a>',
        '<a href="./install.md">Unconverted source link</a>',
        '<a href="#missing">Missing fragment</a>',
        '<link rel="stylesheet" href="/kora/missing.css">',
        '<img src="/kora/missing.png">',
    ],
)
def test_site_rejects_broken_navigation_or_assets(tmp_path: Path, markup: str) -> None:
    page = page_with_links(tmp_path, markup)

    with pytest.raises(ValueError, match="link"):
        check_links(tmp_path, {"": page})


@pytest.mark.parametrize(
    ("original", "translation", "reason"),
    [
        ("kora up", "kora run", "examples differ"),
        ("", "", "missing tutorial graph"),
        ("@graph()", "@graph()", "failed compilation"),
        ("@Graph()", "@Graph()", "failed compilation"),
    ],
)
def test_site_refuses_invalid_tutorial_examples(
    tmp_path: Path, original: str, translation: str, reason: str
) -> None:
    source = tmp_path / "first-graph.md"
    translated = tmp_path / "localized.md"
    source.write_text(f'```python title="graph.py"\n{original}\n```\n')
    translated.write_text(f'```python title="graph.py"\n{translation}\n```\n')

    with pytest.raises(ValueError, match=reason):
        check_examples(source, translated)
