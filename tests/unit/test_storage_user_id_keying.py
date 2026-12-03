"""Tests for per-user storage re-keyed by User.id (issue #91 §0).

Every storage service must use ``user_id: int`` subdirectories instead of
``f"{username}_"`` flat-file prefixes.  Ownership is implicit: a caller can
only reach its own ``{user_id}/`` subtree.
"""

from pathlib import Path

from app.services.report_storage_service import ReportStorageService

# ── ReportStorageService ─────────────────────────────────────────────


def test_report_saved_under_user_id_subdir(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    res = svc.save_report(
        user_id=42, original_filename="plan.pdf", report_content="# Report"
    )
    assert Path(res["file_path"]).parent == tmp_path / "42"


def test_report_list_scoped_to_user(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    svc.save_report(user_id=1, original_filename="a.pdf", report_content="r1")
    svc.save_report(user_id=2, original_filename="b.pdf", report_content="r2")
    assert len(svc.list_reports(user_id=1)) == 1
    assert len(svc.list_reports(user_id=2)) == 1


def test_report_get_and_delete(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    res = svc.save_report(
        user_id=7, original_filename="x.pdf", report_content="hello"
    )
    filename = res["filename"]
    assert svc.get_report_path(user_id=7, filename=filename) is not None
    assert svc.delete_report(user_id=7, filename=filename) is True
    assert svc.get_report_path(user_id=7, filename=filename) is None


def test_report_cannot_access_other_users_file(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    res = svc.save_report(
        user_id=1, original_filename="secret.pdf", report_content="mine"
    )
    filename = res["filename"]
    # User 2 must not see user 1's report
    assert svc.get_report_path(user_id=2, filename=filename) is None
    assert svc.delete_report(user_id=2, filename=filename) is False


def test_report_list_empty_for_missing_user(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    assert svc.list_reports(user_id=999) == []


def test_report_no_collision_between_same_original_name(tmp_path):
    svc = ReportStorageService(base_dir=str(tmp_path))
    r1 = svc.save_report(
        user_id=1, original_filename="a.pdf", report_content="u1"
    )
    r2 = svc.save_report(
        user_id=2, original_filename="a.pdf", report_content="u2"
    )
    # Both files exist independently
    assert Path(r1["file_path"]).exists()
    assert Path(r2["file_path"]).exists()
    assert r1["file_path"] != r2["file_path"]
