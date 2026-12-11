"""The cryptography coverage ledger (docs/operations/crypto-inventory.md; dec-sec step 05).

The ledger is the only per-path coverage record. Every inventoried row (TLS, UPD, SSH, MNT, SIG, SYM, HASH) appears
exactly once in its Coverage state table with an allowed state, an accountable owner, an evidence reference or date,
and a next action, so no path is left without an explicit state. The acceptance runbook and the follow-on backlog
link to the ledger instead of keeping their own coverage statuses.

Standard library only.
"""

from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs" / "operations"
LEDGER = (DOCS / "crypto-inventory.md").read_text()
ROW_ID = re.compile(r"^\| ((?:TLS|UPD|SSH|MNT|SIG|SYM|HASH)-\d\d) \|", re.MULTILINE)
STATES = {"measured", "pending prerequisite", "provider-limited", "failed", "documented limitation", "kept"}


def coverage_rows() -> dict[str, list[str]]:
    section = LEDGER.split("## Coverage state", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if re.fullmatch(r"(TLS|UPD|SSH|MNT|SIG|SYM|HASH)-\d\d", cells[0]):
            assert cells[0] not in rows, f"{cells[0]} listed twice"
            rows[cells[0]] = cells
    return rows


def test_every_inventoried_row_has_exactly_one_coverage_state():
    inventoried = set(ROW_ID.findall(LEDGER.split("## Coverage state", 1)[0]))
    assert inventoried, "no inventory rows found"
    assert set(coverage_rows()) == inventoried


def test_each_state_is_allowed_and_has_an_owner_evidence_and_next_action():
    for row_id, (_, state, owner, evidence, action) in coverage_rows().items():
        assert state in STATES, (row_id, state)
        assert owner and evidence and action, row_id


def test_a_measured_row_names_a_date():
    for row_id, (_, state, _, evidence, _) in coverage_rows().items():
        if state == "measured":
            assert re.search(r"20\d\d-\d\d-\d\d", evidence), row_id


def test_the_ledger_never_claims_complete_post_quantum_protection():
    text = LEDGER.lower()
    assert "not complete post-quantum" in text or "never complete post-quantum" in text
    assert "fully post-quantum" not in text.replace("not fully post-quantum", "")


def test_the_runbook_and_backlog_link_the_ledger_instead_of_keeping_states():
    for name in ("crypto-acceptance.md", "crypto-followups.md"):
        text = (DOCS / name).read_text()
        assert "crypto-inventory.md" in text, name
        assert "## Coverage state" not in text, name
