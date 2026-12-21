"""OPF discovery, normalization, containment, and sidecar contract tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from grimmlink_adapter.models.opf_metadata import CanonicalMetadata
from grimmlink_adapter.opf.parser import (
    AmbiguousOPFError,
    UnsafePathError,
    discover_opf,
    grimmory_file_fingerprint,
    parse_opf,
)
from grimmlink_adapter.opf.sidecar import sidecar_payload, write_sidecars

OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>  The Title  </dc:title>
    <dc:creator>Author One</dc:creator><dc:creator>Author Two</dc:creator>
    <dc:publisher>Publisher</dc:publisher><dc:date>2026-09-27</dc:date>
    <dc:language>th</dc:language><dc:subject>Fiction</dc:subject>
    <dc:identifier id="isbn">978-1-2345-6789-7</dc:identifier>
    <meta name="calibre:series" content="Series Name" />
    <meta name="calibre:series_index" content="1" />
    <meta name="cover" content="cover-image" />
  </metadata>
  <manifest><item id="cover-image" href="cover.jpg" media-type="image/jpeg" /></manifest>
</package>"""


def test_parse_normalizes_metadata_and_cover(tmp_path: Path) -> None:
    opf = tmp_path / "metadata.opf"
    (tmp_path / "cover.jpg").write_bytes(b"\xff\xd8\xffcover")
    opf.write_text(OPF, encoding="utf-8")

    document = parse_opf(opf, root=tmp_path)

    assert document.metadata.title == "The Title"
    assert document.metadata.authors == ["Author One", "Author Two"]
    assert document.metadata.series is not None
    assert document.metadata.series.number == 1
    assert document.metadata.isbn13 == "9781234567897"
    assert document.metadata.published_date == "2026-09-27"
    assert document.cover_path == (tmp_path / "cover.jpg").resolve()


@pytest.mark.parametrize(
    ("opf_date", "expected"),
    [
        ("2018-10-14T17:00:00+00:00", "2018-10-14"),
        ("2018", "2018-01-01"),
        ("not-a-date", None),
    ],
)
def test_published_date_matches_grimmory_local_date_parsing(
    tmp_path: Path, opf_date: str, expected: str | None,
) -> None:
    opf = tmp_path / "metadata.opf"
    opf.write_text(OPF.replace("2026-09-27", opf_date), encoding="utf-8")

    document = parse_opf(opf, root=tmp_path)

    assert document.metadata.published_date == expected


def test_discovery_is_deterministic_and_rejects_ambiguity(tmp_path: Path) -> None:
    book = tmp_path / "book.epub"
    book.write_bytes(b"book")
    (tmp_path / "book.opf").write_text(OPF, encoding="utf-8")
    assert discover_opf(book, root=tmp_path).name == "book.opf"

    (tmp_path / "metadata.opf").write_text(OPF, encoding="utf-8")
    with pytest.raises(AmbiguousOPFError):
        discover_opf(book, root=tmp_path)


def test_discovery_treats_brackets_in_book_name_literally(tmp_path: Path) -> None:
    book = tmp_path / "Novel [รักนี้ผีจัดให้].pdf"
    book.write_bytes(b"book")
    opf = tmp_path / "Novel [รักนี้ผีจัดให้].opf"
    opf.write_text(OPF, encoding="utf-8")
    assert discover_opf(book, root=tmp_path) == opf


def test_discovery_rejects_path_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.opf"
    outside.write_text(OPF, encoding="utf-8")
    with pytest.raises(UnsafePathError):
        parse_opf(outside, root=tmp_path)


def test_sidecar_uses_object_cover_and_never_legacy_string(tmp_path: Path) -> None:
    metadata = CanonicalMetadata(title="Title", authors=["Author"])
    payload = sidecar_payload(metadata, "book.cover.jpg")
    assert payload["cover"] == {"source": "external", "path": "book.cover.jpg"}
    assert not isinstance(payload["cover"], str)

    book = tmp_path / "book.epub"
    book.write_bytes(b"original")
    cover = tmp_path / "source.jpg"
    cover.write_bytes(b"\xff\xd8\xffcover")
    metadata_path, cover_path = write_sidecars(book, metadata, cover)
    assert json.loads(metadata_path.read_text(encoding="utf-8"))["cover"]["path"] == "book.cover.jpg"
    assert cover_path is not None and cover_path.read_bytes() == b"\xff\xd8\xffcover"
    assert book.read_bytes() == b"original"


def test_grimmory_fingerprint_matches_java_partial_md5_offsets(tmp_path: Path) -> None:
    path = tmp_path / "fingerprint.bin"
    content = bytes(index % 251 for index in range(5000))
    path.write_bytes(content)

    expected = hashlib.md5()
    for offset in (0, 1024, 4096):
        expected.update(content[offset:offset + 1024])

    assert grimmory_file_fingerprint(path) == expected.hexdigest()


def test_thai_episode_index_preserves_title(tmp_path: Path):
    path = tmp_path / "Book.opf"
    path.write_text(
        '<package><metadata><title>Book ตอนที่ 1</title>'
        '<meta name="calibre:series" content="Book"/>'
        '<meta name="calibre:series_index" content="ตอนที่ 1"/>'
        '</metadata></package>', encoding="utf-8",
    )
    metadata = parse_opf(path, tmp_path).metadata
    assert metadata.title == "Book ตอนที่ 1"
    assert metadata.series and metadata.series.number == 1
