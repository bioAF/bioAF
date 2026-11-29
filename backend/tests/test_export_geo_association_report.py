"""``python -m app.cli.export_geo_association_report <name>``: the fixed command behind ./bioaf geo-association-report.

It streams one private advisory report from the report volume to stdout for the host operator, accepting only a
report basename in the advisory's own format and never following a link. Exit 0 streamed, 4 no such report in the
volume (the host then looks for a historical report in backups/), 64 a name outside the format.
"""

from __future__ import annotations

import pytest

from app.cli import export_geo_association_report as export

NAME = "bioaf_geo_association_advisory_155_20261128T101500Z.jsonl"


@pytest.fixture
def reports(tmp_path, monkeypatch):
    from app.config import settings

    directory = tmp_path / "advisories"
    directory.mkdir()
    monkeypatch.setattr(settings, "geo_association_advisory_reports_dir", str(directory))
    return directory


def test_a_report_is_streamed_exactly(reports, capsysbinary):
    (reports / NAME).write_bytes(b'{"policy_revision": 1}\n{"file_id": 7}\n')
    assert export.main([NAME]) == 0
    assert capsysbinary.readouterr().out == b'{"policy_revision": 1}\n{"file_id": 7}\n'


@pytest.mark.parametrize(
    "name",
    [
        "../etc/passwd",
        "/etc/passwd",
        "bioaf_geo_association_advisory_155.jsonl",
        f"{NAME}/x",
        "",
        NAME + ".bak",
        "bioaf_geo_association_advisory_15 5_20261128T101500Z.jsonl",
    ],
)
def test_names_outside_the_report_format_are_refused(reports, name, capsys):
    assert export.main([name]) == 64
    assert capsys.readouterr().out == ""


def test_a_missing_report_says_so_without_output(reports, capsys):
    assert export.main([NAME]) == 4
    assert capsys.readouterr().out == ""


def test_a_link_at_the_report_name_is_not_followed(reports, tmp_path, capsys):
    secret = tmp_path / "secret"
    secret.write_text("not a report")
    (reports / NAME).symlink_to(secret)
    assert export.main([NAME]) != 0
    assert "not a report" not in capsys.readouterr().out


def test_extra_arguments_are_refused(reports):
    assert export.main([NAME, "--anything"]) == 64
