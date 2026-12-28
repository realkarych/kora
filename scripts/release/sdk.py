import json
import shutil
import sys
import tomllib
from pathlib import Path

from scripts.release.version import tag_version

PACKAGES = (
    "cel",
    "client",
    "errors",
    "eval",
    "extensions",
    "graph",
    "harness",
    "ir",
    "models",
    "observability",
    "policy",
    "protocols",
)
DEPENDENCIES = (
    "anyio",
    "certifi",
    "httpcore",
    "httpx",
    "jsonschema",
    "packaging",
    "pydantic",
    "referencing",
    "ruamel-yaml",
    "structlog",
)


def stage_sdk(directory: Path, tag: str) -> None:
    version = tag_version(tag)
    root = tomllib.loads(Path("pyproject.toml").read_text())
    pins = {dep.partition("==")[0]: dep for dep in root["project"]["dependencies"]}
    dependencies = [pins[name] for name in DEPENDENCIES]
    directory.mkdir()
    (directory / "pyproject.toml").write_text(f"""\
[build-system]
requires = {json.dumps(root["build-system"]["requires"])}
build-backend = "hatchling.build"

[project]
name = "kora-ai"
version = "{version}"
description = "Python SDK for defining Kora graphs and calling the Kora API"
authors = [{{name = "Andrey Karchevsky", email = "karych@karych.ru"}}]
readme = "README.md"
requires-python = ">=3.11"
license = "Apache-2.0"
license-files = ["LICENSE"]
dependencies = {json.dumps(dependencies)}
classifiers = ["Programming Language :: Python :: 3 :: Only", "Typing :: Typed"]

[project.urls]
Documentation = "https://realkarych.github.io/kora/integrations/"
Repository = "https://github.com/realkarych/kora"
Issues = "https://github.com/realkarych/kora/issues"

[tool.hatch.build.targets.wheel]
packages = ["src/kora"]

[tool.hatch.build.targets.sdist]
include = ["/src", "/pyproject.toml", "/README.md", "/LICENSE"]
""")
    shutil.copyfile("LICENSE", directory / "LICENSE")
    shutil.copyfile("scripts/release/sdk.md", directory / "README.md")
    source = Path("src/kora")
    files = [source / "__init__.py", source / "py.typed"]
    for package in PACKAGES:
        files.extend((source / package).rglob("*.py"))
    files.extend((source / "ir/artifact_schemas").glob("*.json"))
    for path in files:
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


if __name__ == "__main__":
    stage_sdk(Path(sys.argv[1]), sys.argv[2])
