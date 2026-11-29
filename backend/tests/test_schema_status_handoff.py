"""The upgrade record and its lock are shared by root backend-init and the non-root serving backend (plan 05C).

backend-init (root) creates ``schema-upgrade.json`` and ``.schema-upgrade.lock`` in update-status/; the serving
backend (65532) later merges its GEO advisory status into the same record under the same lock. The status
directory's ACL lets 65532 create entries there, but files root created stay root's: the lock must be usable
without write access to the lock file, and the record is replaced by rename, never rewritten in place.
"""

from __future__ import annotations

import json

from app import schema_upgrade


def test_the_lock_and_record_work_when_both_files_are_read_only_to_this_process(tmp_path, monkeypatch):
    from app.config import settings

    status = tmp_path / "update-status"
    monkeypatch.setattr(settings, "update_status_dir", str(status))
    head = schema_upgrade.code_head()
    schema_upgrade.write_status({"status": "completed", "step": "validated", "target_revision": head})
    lock = status / ".schema-upgrade.lock"
    record = status / schema_upgrade.STATUS_FILE
    # As root-created files look to the serving UID: readable, not writable.
    lock.chmod(0o444)
    record.chmod(0o444)

    assert schema_upgrade.update_advisory("geo_association_advisory", {"status": "completed"}, head)

    saved = json.loads(record.read_text())
    assert saved["status"] == "completed" and saved["geo_association_advisory"] == {"status": "completed"}
    assert oct(record.stat().st_mode & 0o777) == "0o444"  # the mode it had, kept across the replacement


def test_a_missing_lock_is_created_readable_by_the_host(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "update_status_dir", str(tmp_path / "update-status"))
    schema_upgrade.write_status({"status": "in_progress"})
    lock = tmp_path / "update-status" / ".schema-upgrade.lock"
    assert lock.exists() and lock.stat().st_mode & 0o044 == 0o044
