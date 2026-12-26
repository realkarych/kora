import json
import re
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urljoin, urlsplit

from kora.dsl import CompileFindings, compile_graph

SITE = "https://realkarych.github.io/kora/"
FENCE = re.compile(r"^```([\w+-]+)[^\n]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)


class Page(HTMLParser):
    def __init__(self, file: Path) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.links: set[str] = set()
        self.language = ""
        self.feed(file.read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if not value:
                continue
            if name == "id":
                self.ids.add(value)
            if name in {"href", "src"}:
                self.links.add(value)
            if tag == "html" and name == "lang":
                self.language = value


def check_examples(source: Path, translation: Path) -> None:
    blocks = FENCE.findall(source.read_text(encoding="utf-8"))
    if blocks != FENCE.findall(translation.read_text(encoding="utf-8")):
        raise ValueError(f"{source.name}: examples differ between languages")
    graphs = [code for kind, code in blocks if kind == "python" and "@graph(" in code]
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
    if not {"index.md", "first-graph.md", "graphs.md"} <= names:
        raise ValueError("Missing overview or tutorial")
    if names != translated:
        raise ValueError(f"Unpaired pages: {sorted(names ^ translated)}")

    pages: dict[str, Page] = {}
    for name in sorted(names):
        check_examples(content / name, content / "ru" / name)
        slug = "" if name == "index.md" else name.removesuffix(".md") + "/"
        for prefix, language in (("", "en"), ("ru/", "ru")):
            route = prefix + slug
            page = Page(output / route / "index.html")
            if page.language != language:
                raise ValueError(f"{route}: expected {language} page")
            pages[route] = page

    for prefix in ("", "ru/"):
        for name in names - {"index.md"}:
            path = f"/kora/{prefix}{Path(name).stem}/"
            if path not in pages[prefix].links:
                raise ValueError(f"Missing from navigation: {path}")
    check_links(output, pages)
    index = (output / "pagefind/pagefind-entry.json").read_text(encoding="utf-8")
    languages = json.loads(index)["languages"]
    for language in ("en", "ru"):
        if languages[language]["page_count"] != len(names):
            raise ValueError(f"Incomplete search index for {language}")


if __name__ == "__main__":
    check_docs(Path("docs"))
