from pathlib import Path

import pytest

from scripts.ci.ubuntu_nfs_apt import Refused, rewrite_source, source_options

ORIGINAL_SIGNER = b"/usr/share/keyrings/ubuntu-archive-keyring.gpg"
STAGED_SIGNER = b"/run/job/attempt/ubuntu-archive-keyring.gpg"
ORIGINAL_URI = b"mirror+file:/etc/apt/apt-mirrors.txt"
AZURE_URI = b"https://azure.archive.ubuntu.com/ubuntu"
NOBLE = b"\n".join(
    (
        b"# Preserve " + ORIGINAL_URI + b" and " + ORIGINAL_SIGNER + b".",
        b"Types: deb",
        b"URIs:\t" + ORIGINAL_URI + b" ",
        b"Suites: noble noble-updates noble-backports",
        b"Components: main universe restricted multiverse",
        b"Signed-By:\t" + ORIGINAL_SIGNER + b"  ",
        b"",
    )
)
SCOPED_NOBLE = NOBLE.replace(b"URIs:\t" + ORIGINAL_URI, b"URIs:\t" + AZURE_URI).replace(
    b"Signed-By:\t" + ORIGINAL_SIGNER, b"Signed-By:\t" + STAGED_SIGNER
)


def test_only_staged_nfs_acquisition_omits_description_translations() -> None:
    source = Path("/run/job/attempt/ubuntu.sources")

    ordinary = source_options(None)
    scoped = source_options(source)

    assert ordinary == ()
    assert scoped == (
        "-o",
        "Dir::Etc::sourcelist=/run/job/attempt/ubuntu.sources",
        "-o",
        "Dir::Etc::sourceparts=/dev/null",
        "-o",
        "Acquire::Languages=none",
    )


def test_scoped_source_changes_only_each_explicit_uri_and_signer() -> None:
    ordinary_suites = b"noble noble-updates noble-backports"
    security_suite = b"noble-security"
    original = (
        NOBLE + b"\n" + NOBLE.replace(ordinary_suites, security_suite).rstrip(b"\n")
    )
    expected = (
        SCOPED_NOBLE
        + b"\n"
        + SCOPED_NOBLE.replace(ordinary_suites, security_suite).rstrip(b"\n")
    )

    scoped = rewrite_source(original, STAGED_SIGNER)
    restored = rewrite_source(scoped, STAGED_SIGNER, restore=True)

    assert scoped == expected
    assert restored == original


@pytest.mark.parametrize(
    "changed",
    [
        NOBLE.replace(
            b"Signed-By:\t" + ORIGINAL_SIGNER, b"Signed-By: /etc/apt/trusted.gpg"
        ),
        NOBLE.partition(b"Signed-By:")[0],
        NOBLE + b"Trusted: yes\n",
        NOBLE.replace(b"Signed-By:", b"# comment\rSigned-By:"),
        NOBLE + b"Signed-By: " + ORIGINAL_SIGNER + b"\n",
        NOBLE.replace(b"Types: deb", b"Types: deb deb-src"),
        NOBLE.replace(
            b"URIs:\t" + ORIGINAL_URI, b"URIs: https://archive.ubuntu.com/ubuntu"
        ),
        NOBLE.replace(b"URIs:\t" + ORIGINAL_URI, b"URIs: " + AZURE_URI),
        NOBLE.replace(
            b"URIs:\t" + ORIGINAL_URI, b"URIs: " + ORIGINAL_URI + b" " + AZURE_URI
        ),
    ],
    ids=[
        "replacement",
        "missing",
        "extra",
        "hidden-signer",
        "duplicate",
        "source-packages",
        "different-archive",
        "azure-as-original-input",
        "extra-uri",
    ],
)
def test_scoped_source_refuses_settings_outside_the_approved_scope(
    changed: bytes,
) -> None:
    signer = STAGED_SIGNER

    with pytest.raises(Refused):
        rewrite_source(changed, signer)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (b"URIs:\t" + AZURE_URI, ORIGINAL_URI),
        (b"URIs:\t" + AZURE_URI, b"http://azure.archive.ubuntu.com/ubuntu"),
        (b"URIs:\t" + AZURE_URI, AZURE_URI + b"/"),
        (b"Signed-By:\t" + STAGED_SIGNER, ORIGINAL_SIGNER),
    ],
    ids=["original-uri", "http", "trailing-slash", "original-signer"],
)
def test_scoped_source_inverse_requires_exact_uri_and_signer(
    field: bytes, value: bytes
) -> None:
    altered = SCOPED_NOBLE.replace(field, field.partition(b"\t")[0] + b"\t" + value)

    with pytest.raises(Refused, match="unexpected URI or signer"):
        rewrite_source(altered, STAGED_SIGNER, restore=True)
