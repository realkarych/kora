from pathlib import Path

import pytest

from scripts.ci.check_docs import Page, check_docs, check_examples, check_links


def page_with_links(directory: Path, markup: str) -> Page:
    source = directory / "index.html"
    source.write_text(markup, encoding="utf-8")
    return Page(source)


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
