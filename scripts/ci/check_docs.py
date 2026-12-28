import json
import re
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urljoin, urlsplit

from pydantic import TypeAdapter

from kora.graph import CompileFindings, compile_graph

SITE = "https://realkarych.github.io/kora/"
MESSAGES: TypeAdapter[dict[str, str]] = TypeAdapter(dict[str, str])
FENCE = re.compile(r"^```([\w+-]+)[^\n]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)


class Page(HTMLParser):
    def __init__(self, file: Path) -> None:
        super().__init__()
        self._file = file
        self.ids: set[str] = set()
        self.links: set[str] = set()
        self.article_links: set[str] = set()
        self.logo = ""
        self._in_article = False
        self.translations: set[tuple[str, str]] = set()
        self.examples: list[str] = []
        self.language = ""
        self.search: dict[str, str] = {}
        self.feed(file.read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "main":
            self._in_article = True
        if tag == "a" and (href := attributes.get("href")):
            if self._in_article:
                self.article_links.add(href)
            if "site-title" in (attributes.get("class") or "").split():
                self.logo = href
        if tag == "a" and (target := attributes.get("hreflang")):
            self.translations.add((target, attributes.get("href") or ""))
        if tag == "button" and (source := attributes.get("data-code")) is not None:
            self.examples.append(source.replace("\x7f", "\n"))
        for name, value in attrs:
            if not value:
                continue
            if name == "id":
                if value in self.ids:
                    raise ValueError(f"{self._file}: duplicate id: {value}")
                self.ids.add(value)
            if name in {"href", "src"}:
                self.links.add(value)
            if tag == "html" and name == "lang":
                self.language = value
            if tag == "site-search" and name == "data-translations":
                self.search = MESSAGES.validate_json(value, strict=True)

    def handle_endtag(self, tag: str) -> None:
        if tag == "main":
            self._in_article = False


def check_overview(prefix: str, pages: dict[str, Page]) -> None:
    home = pages[prefix]
    root = f"/kora/{prefix}"
    destinations = {
        "#example",
        "install/",
        "ci-tutorial/",
        "runs/#lost",
        "runs/#wrong",
        "runs/#cost",
        "runs/#stop",
        "coding/#patch",
        "troubleshoot/#access",
        "improve/",
        "compare/",
        "troubleshoot/#client",
        "cli/",
        "troubleshoot/",
    }
    links = {urljoin(root, href) for href in home.article_links}
    if missing := {root + path for path in destinations} - links:
        raise ValueError(f"{root}: missing overview links: {sorted(missing)}")
    for lesson in ("ci-tutorial", "ci-run", "ci-check", "ci-improve"):
        page = pages[f"{prefix}{lesson}/"]
        if root not in page.article_links:
            raise ValueError(f"{prefix}{lesson}: missing overview breadcrumb")
    if "/kora/graph.py" not in pages[f"{prefix}ci-tutorial/"].article_links:
        raise ValueError(f"{prefix}ci-tutorial: missing graph download")


def check_search(catalog: Path, pages: dict[str, Page]) -> None:
    messages = MESSAGES.validate_json(catalog.read_bytes(), strict=True)
    expected = {
        key.removeprefix("pagefind."): value
        for key, value in messages.items()
        if key.startswith("pagefind.")
    }
    required = {"clear_search", "zero_results", "one_result", "many_results"}
    if not required <= expected.keys() or not all(s.strip() for s in expected.values()):
        raise ValueError("Incomplete Russian search messages")
    for route, page in pages.items():
        if page.language == "ru" and not expected.items() <= page.search.items():
            raise ValueError(f"{route}: missing or incorrect Russian search messages")


def check_examples(source: Path, translation: Path) -> list[str]:
    blocks = FENCE.findall(source.read_text(encoding="utf-8"))
    if blocks != FENCE.findall(translation.read_text(encoding="utf-8")):
        raise ValueError(f"{source.name}: examples differ between languages")
    graphs = [
        code
        for kind, code in blocks
        if kind == "python" and re.search(r"@[Gg]raph\s*\(", code)
    ]
    if source.stem in {"first-graph", "graphs"} and not graphs:
        raise ValueError(f"{source.name}: missing tutorial graph")
    for number, code in enumerate(graphs, start=1):
        with TemporaryDirectory() as folder:
            graph = Path(folder) / "graph.py"
            graph.write_text(code, encoding="utf-8")
            result = compile_graph(graph)
        if isinstance(result, CompileFindings):
            codes = ", ".join(issue.code for issue in result.diagnostics.errors)
            raise ValueError(
                f"{source.name}: graph {number} failed compilation: {codes}"
            )
    return [code.removesuffix("\n") for _, code in blocks]


def check_article(route: str, page: Page, examples: list[str]) -> None:
    alternate = (
        ("en", f"/kora/{route.removeprefix('ru/')}")
        if route.startswith("ru/")
        else ("ru", f"/kora/ru/{route}")
    )
    if page.translations != {alternate}:
        raise ValueError(f"{route}: expected language switch to {alternate[1]}")
    if page.examples != examples:
        raise ValueError(f"{route}: copy buttons differ from source examples")


def check_links(output: Path, pages: dict[str, Page]) -> None:
    for route, page in pages.items():
        for link in sorted(page.links):
            url = urlsplit(urljoin(SITE + route, link))
            if url.netloc != urlsplit(SITE).netloc:
                continue
            path = unquote(url.path)
            target = path.removeprefix("/kora/")
            if target == path or target.startswith("/") or ".." in target.split("/"):
                raise ValueError(f"{route}: link outside project: {link}")
            if target in pages:
                fragment = unquote(url.fragment)
                if not fragment or fragment in pages[target].ids:
                    continue
            elif (output / target).is_file():
                continue
            raise ValueError(f"{route}: broken link: {link}")


def check_docs(directory: Path) -> None:
    content = directory / "src/content/docs"
    output = directory / "dist"
    reserved = output / "apt"
    if reserved.exists() or reserved.is_symlink():
        raise ValueError("The /apt/ path is reserved for signed packages")
    names = {path.name for path in content.glob("*.md")}
    translated = {path.name for path in (content / "ru").glob("*.md")}
    required = {
        "index.md",
        "ci-tutorial.md",
        "ci-run.md",
        "ci-check.md",
        "ci-improve.md",
        "improve.md",
        "first-graph.md",
        "graphs.md",
    }
    if not required <= names:
        raise ValueError("Missing overview or tutorial")
    if names != translated:
        raise ValueError(f"Unpaired pages: {sorted(names ^ translated)}")

    pages: dict[str, Page] = {}
    for name in sorted(names):
        examples = check_examples(content / name, content / "ru" / name)
        slug = "" if name == "index.md" else name.removesuffix(".md") + "/"
        for prefix, language in (("", "en"), ("ru/", "ru")):
            route = prefix + slug
            page = Page(output / route / "index.html")
            if page.language != language:
                raise ValueError(f"{route}: expected {language} page")
            if page.logo != f"/kora/{prefix}":
                raise ValueError(f"{route}: logo must link to the localized overview")
            check_article(route, page, examples)
            pages[route] = page

    for prefix in ("", "ru/"):
        check_overview(prefix, pages)
        for name in names - {"index.md"}:
            path = f"/kora/{prefix}{Path(name).stem}/"
            if path not in pages[prefix].links:
                raise ValueError(f"Missing from navigation: {path}")
    graph = directory.parent / "examples/ci-decision/graph.py"
    if (output / "graph.py").read_bytes() != graph.read_bytes():
        raise ValueError("Tutorial download differs from ci-decision/graph.py")
    check_links(output, pages)
    check_search(directory / "src/content/i18n/ru.json", pages)
    index = (output / "pagefind/pagefind-entry.json").read_text(encoding="utf-8")
    languages = json.loads(index)["languages"]
    for language in ("en", "ru"):
        if languages[language]["page_count"] != len(names):
            raise ValueError(f"Incomplete search index for {language}")


if __name__ == "__main__":
    check_docs(Path("docs"))
