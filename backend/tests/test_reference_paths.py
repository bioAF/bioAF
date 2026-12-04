"""One path policy for every name that becomes a Reference Dataset object key.

Browser file names, URL-derived names, recovery entries, expected-file manifests and archive
members all pass the same rules before any key is built: safe relative subdirectories are kept;
absolute paths, traversal, backslashes, encoded traversal aliases, control characters and names
that collide after normalization are refused.
"""

from __future__ import annotations

import io
import tarfile

import pytest

from app.exceptions import ValidationError
from app.services.reference_paths import ReferencePathSet, archive_member_path, reference_path


@pytest.mark.parametrize(
    "name",
    [
        "genome.fa",
        "index/star/SA",
        "GRCh38 primary assembly.fa.gz",
        "annotations/gencode.v45.gtf",
        "café/notes.txt",
    ],
)
def test_safe_names_and_relative_subdirectories_are_kept(name):
    assert reference_path(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../genome.fa",
        "index/../../etc/passwd",
        "index/./SA",
        "/etc/passwd",
        "index//SA",
        "index/",
        "index\\SA",
        "..\\genome.fa",
        "%2e%2e/genome.fa",
        "index/%2E%2E/SA",
        "a%2fb",
        "a%5cb",
        "genome\x00.fa",
        "genome\n.fa",
        "x" * 256,
        "/".join(["d"] * 300),
    ],
)
def test_unsafe_names_are_refused_before_a_key_exists(name):
    with pytest.raises(ValidationError):
        reference_path(name)


def test_a_name_is_kept_in_one_unicode_form():
    decomposed = "café.txt"
    assert reference_path(decomposed) == "café.txt"


def test_duplicate_and_normalized_colliding_names_are_refused_within_one_dataset():
    names = ReferencePathSet()
    names.add("genome.fa")
    names.add("index/SA")
    for colliding in ("genome.fa", "Genome.FA", "index/sa", "café", "café"):
        if colliding.startswith("caf"):
            continue
        with pytest.raises(ValidationError, match="more than once"):
            names.add(colliding)
    names.add("café")
    with pytest.raises(ValidationError, match="more than once"):
        names.add("café")


def _member(name: str, kind=tarfile.REGTYPE, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info


def test_archive_regular_members_use_the_same_policy_and_a_leading_dot_directory_is_dropped():
    assert archive_member_path(_member("genome.fa")) == "genome.fa"
    assert archive_member_path(_member("./index/SA")) == "index/SA"
    assert archive_member_path(_member("star/")) is None  # a plain directory carries no bytes
    assert archive_member_path(_member("star", tarfile.DIRTYPE)) is None


@pytest.mark.parametrize(
    "member",
    [
        _member("../escape.fa"),
        _member("/abs.fa"),
        _member("a\\b.fa"),
        _member("./../x"),
        _member("link.fa", tarfile.SYMTYPE, "/etc/passwd"),
        _member("hard.fa", tarfile.LNKTYPE, "genome.fa"),
        _member("dev", tarfile.CHRTYPE),
        _member("blk", tarfile.BLKTYPE),
        _member("pipe", tarfile.FIFOTYPE),
    ],
)
def test_archive_traversal_links_and_special_entries_are_refused(member):
    with pytest.raises(ValidationError):
        archive_member_path(member)


def test_a_real_archive_with_a_traversing_member_is_refused():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"x"
        info = tarfile.TarInfo("../../outside")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r|") as tf:
        with pytest.raises(ValidationError):
            for member in tf:
                archive_member_path(member)
