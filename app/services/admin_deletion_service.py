"""관리자용 삭제 서비스.

사용자/대화/보고서의 hard delete와 연관 파일 정리를 담당한다.
모든 권한·CSRF 검증은 호출 측(라우터)에서 처리한다.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.analysis_reports import AnalysisReport
from app.models.chat_sessions import ChatSession
from app.models.simulation_session import SimulationSession
from app.models.users import User
from app.services.admin_export_service import LESSONPLAN_BASE_DIR
from app.utils.logging import log_user_action

logger = logging.getLogger(__name__)
STATIC_UPLOADS_DIR = "app/static/uploads"
SIMULATION_REPORTS_DIR = "app/static/reports"


class StoreCleanupError(Exception):
    """사용자 File Search 스토어를 지우지 못했다. DB와 파일은 그대로다 (#466)."""


class AdminDeletionService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ----- 사용자 -----
    async def delete_user(
        self,
        target_user_id: int,
        current_admin_id: int,
    ) -> dict[str, Any]:
        if target_user_id == current_admin_id:
            raise PermissionError("자기 자신은 삭제할 수 없습니다.")

        result = await self.db.execute(
            select(User).where(User.id == target_user_id)
        )
        user = result.scalar_one_or_none()
        if user is None:
            raise LookupError("사용자를 찾을 수 없습니다.")
        if user.is_admin:
            raise PermissionError("관리자 계정은 삭제할 수 없습니다.")

        # 파일 정리를 위해 보고서 목록을 먼저 수집
        reports_result = await self.db.execute(
            select(AnalysisReport).where(
                AnalysisReport.user_id == target_user_id
            )
        )
        reports_snapshot = list(reports_result.scalars().all())
        # 운영 DB는 FK cascade로 커밋 후 행이 사라지므로 삭제 전에 수집 (#162)
        sim_paths = set(
            (
                await self.db.scalars(
                    select(SimulationSession.feedback_report_path).where(
                        SimulationSession.user_id == target_user_id,
                        SimulationSession.feedback_report_path.is_not(None),
                    )
                )
            ).all()
        )

        # 스토어를 DB보다 먼저 지운다. 실패하면 사용자 행이 남아
        # 같은 삭제를 다시 누를 수 있다 (#466)
        await self._delete_file_search_store(target_user_id)

        # DB 삭제 — relationship cascade가 세션/메시지/프로필 처리
        await self.db.delete(user)
        await self.db.commit()

        md_count = await self._remove_report_md_files(reports_snapshot)
        md_count += self._unlink_files(sim_paths)
        upload_count = await self._remove_user_upload_files(
            target_user_id, reports_snapshot
        )
        files_removed = md_count + upload_count

        log_user_action(
            user_id=current_admin_id,
            action="admin_user_delete",
            details={
                "target_user_id": target_user_id,
                "md_files_removed": md_count,
                "upload_files_removed": upload_count,
                "file_search_store_cleanup_attempted": True,
            },
            success=True,
        )
        return {"ok": True, "deleted": 1, "files_removed": files_removed}

    # ----- 대화 세션 -----
    async def delete_chat_session(
        self,
        session_id: int,
        current_admin_id: int,
    ) -> dict[str, Any]:
        result = await self.db.execute(
            select(ChatSession).where(ChatSession.id == session_id)
        )
        session = result.scalar_one_or_none()
        if session is None:
            raise LookupError("대화 세션을 찾을 수 없습니다.")

        await self.db.delete(session)  # cascade: messages
        await self.db.commit()

        log_user_action(
            user_id=current_admin_id,
            action="admin_chat_session_delete",
            details={"session_id": session_id},
            success=True,
        )
        return {"ok": True, "deleted": 1, "files_removed": 0}

    # ----- 분석 보고서 -----
    async def delete_analysis_report(
        self,
        report_id: int,
        current_admin_id: int,
    ) -> dict[str, Any]:
        result = await self.db.execute(
            select(AnalysisReport).where(AnalysisReport.id == report_id)
        )
        report = result.scalar_one_or_none()
        if report is None:
            raise LookupError("분석 보고서를 찾을 수 없습니다.")

        # delete_user와 동일 순서: DB commit 먼저, 그 다음 파일 제거.
        # 파일 제거가 실패해도 고아 DB 행이 남지 않도록 한다
        # (expire_on_commit=False라 in-memory 속성은 commit 후에도 유효).
        reports_snapshot = [report]

        await self.db.delete(report)
        await self.db.commit()

        files_removed = await self._remove_report_md_files(reports_snapshot)
        files_removed += await self._remove_unreferenced_lessonplans(
            reports_snapshot
        )

        log_user_action(
            user_id=current_admin_id,
            action="admin_analysis_report_delete",
            details={
                "report_id": report_id,
                "files_removed": files_removed,
            },
            success=True,
        )
        return {
            "ok": True,
            "deleted": 1,
            "files_removed": files_removed,
        }

    # ----- bulk -----
    async def bulk_delete_sessions(
        self,
        user_id: int,
        session_ids: list[int],
        current_admin_id: int,
    ) -> dict[str, Any]:
        if not session_ids:
            return {"ok": True, "deleted": 0, "files_removed": 0}

        # dedup, preserve insertion order (audit log 가독성 유지)
        session_ids = list(dict.fromkeys(session_ids))

        rows = await self.db.execute(
            select(ChatSession).where(ChatSession.id.in_(session_ids))
        )
        sessions = list(rows.scalars().all())

        # 모든 세션이 user_id에 속해야 한다
        bad = [s.id for s in sessions if s.user_id != user_id]
        if len(sessions) != len(session_ids) or bad:
            raise ValueError(
                "요청한 세션 중 일부가 해당 사용자 소유가 아니거나 "
                "존재하지 않습니다."
            )

        for session in sessions:
            await self.db.delete(session)
        await self.db.commit()

        log_user_action(
            user_id=current_admin_id,
            action="admin_chat_session_bulk_delete",
            details={
                "target_user_id": user_id,
                "session_ids": session_ids,
            },
            success=True,
        )
        return {
            "ok": True,
            "deleted": len(sessions),
            "files_removed": 0,
        }

    async def bulk_delete_reports(
        self,
        user_id: int,
        report_ids: list[int],
        current_admin_id: int,
    ) -> dict[str, Any]:
        if not report_ids:
            return {"ok": True, "deleted": 0, "files_removed": 0}

        # dedup, preserve insertion order (audit log 가독성 유지)
        report_ids = list(dict.fromkeys(report_ids))

        rows = await self.db.execute(
            select(AnalysisReport).where(AnalysisReport.id.in_(report_ids))
        )
        reports = list(rows.scalars().all())

        bad = [r.id for r in reports if r.user_id != user_id]
        if len(reports) != len(report_ids) or bad:
            raise ValueError(
                "요청한 보고서 중 일부가 해당 사용자 소유가 아니거나 "
                "존재하지 않습니다."
            )

        # delete_user와 동일 순서: DB commit 먼저, 그 다음 파일 제거.
        # expire_on_commit=False라 in-memory 속성은 commit 후에도 유효하다.
        reports_snapshot = list(reports)

        for report in reports:
            await self.db.delete(report)
        await self.db.commit()

        files_removed = await self._remove_report_md_files(reports_snapshot)
        files_removed += await self._remove_unreferenced_lessonplans(
            reports_snapshot
        )

        log_user_action(
            user_id=current_admin_id,
            action="admin_analysis_report_bulk_delete",
            details={
                "target_user_id": user_id,
                "report_ids": report_ids,
                "files_removed": files_removed,
            },
            success=True,
        )
        return {
            "ok": True,
            "deleted": len(reports),
            "files_removed": files_removed,
        }

    # ----- 파일 정리 헬퍼 -----
    async def _delete_file_search_store(
        self,
        user_id: int,
    ) -> None:
        """업로드 행이 가리키는 File Search 스토어를 삭제한다. 실패하면 StoreCleanupError."""
        try:
            from app.services.file_search_service import (
                FileSearchService,
            )
            from app.services.simulation.lessonplan_source import (
                get_store_ids,
            )

            service = FileSearchService()
            for store_id in await get_store_ids(self.db, user_id):
                await service.delete_store(store_id)
        except Exception as exc:
            # 원문에는 응답 헤더 줄이 섞일 수 있어 종류만 남긴다 (#368)
            logger.warning(
                "File Search 스토어 삭제 실패: user_id=%s, %s",
                user_id,
                type(exc).__name__,
            )
            raise StoreCleanupError(f"user_id={user_id}") from None

    async def _remove_report_md_files(
        self, reports: list[AnalysisReport]
    ) -> int:
        """DB에서 더 이상 참조하지 않는 report_path(.md) 파일을 삭제한다."""
        report_paths = {
            report.report_path for report in reports if report.report_path
        }
        if not report_paths:
            return 0

        removed = 0
        for report_path in sorted(report_paths):
            result = await self.db.execute(
                text(
                    "SELECT count(1) FROM analysis_reports "
                    "WHERE report_path = :path"
                ),
                {"path": report_path},
            )
            if result.scalar_one() != 0:
                continue

            path = Path(report_path)
            if not path.is_file() or path.is_symlink():
                continue
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("파일 삭제 실패: path=%s, err=%s", path, exc)
        return removed

    def _unlink_files(self, paths: set[str]) -> int:
        """시뮬레이션 피드백 보고서 등 참조 검사 없이 지울 파일 (#162)."""
        removed = 0
        base = Path(SIMULATION_REPORTS_DIR).resolve()
        for raw in sorted(paths):
            path = Path(raw)
            if not path.is_file() or path.is_symlink():
                continue
            if not path.resolve().is_relative_to(base):
                logger.warning("보고서 디렉터리 밖 경로 건너뜀: %s", path)
                continue
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("파일 삭제 실패: %s (%s)", path, exc)
        return removed

    async def _remove_unreferenced_lessonplans(
        self, reports: list[AnalysisReport]
    ) -> int:
        """DB에서 더 이상 참조하지 않는 lessonplan 파일을 삭제한다."""
        upload_ids_by_file: dict[tuple[int, str], int | None] = {}
        for report in reports:
            if not report.lessonplan_filename:
                continue
            key = (report.user_id, report.lessonplan_filename)
            if key not in upload_ids_by_file or report.upload_id is None:
                upload_ids_by_file[key] = report.upload_id
        if not upload_ids_by_file:
            return 0

        removed = 0
        for (user_id, name), upload_id in sorted(upload_ids_by_file.items()):
            path = self._resolve_lessonplan_path(
                name,
                user_id=user_id,
                upload_id=upload_id,
            )
            user_scoped = self._is_user_scoped_lessonplan_path(path, user_id)
            if user_scoped:
                result = await self.db.execute(
                    text(
                        "SELECT count(1) FROM analysis_reports "
                        "WHERE user_id = :user_id "
                        "AND lessonplan_filename = :name"
                    ),
                    {"user_id": user_id, "name": name},
                )
            else:
                result = await self.db.execute(
                    text(
                        "SELECT count(1) FROM analysis_reports "
                        "WHERE lessonplan_filename = :name"
                    ),
                    {"name": name},
                )
            if result.scalar_one() != 0:
                continue
            # 시뮬레이션 세션이 이 지도안 업로드를 참조하면 원본을 보존한다.
            # (업로드 행은 보고서 삭제로 지우지 않으므로 파일만 지우면
            # 시뮬레이션·내보내기에서 원본이 MISSING이 된다.)
            # 공용 레거시 경로는 다른 사용자의 시뮬레이션 참조도 확인한다.
            if await self._lessonplan_used_by_simulation(
                user_id if user_scoped else None, name
            ):
                continue

            if not path.is_file() or path.is_symlink():
                continue
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("파일 삭제 실패: path=%s, err=%s", path, exc)
        return removed

    async def _lessonplan_used_by_simulation(
        self, user_id: int | None, filename: str
    ) -> bool:
        """user_id가 None이면 모든 사용자의 참조를 확인한다."""
        result = await self.db.execute(
            text(
                "SELECT count(1) FROM simulation_sessions s "
                "JOIN lessonplan_uploads u ON u.id = s.upload_id "
                "WHERE (:user_id IS NULL OR u.user_id = :user_id) "
                "AND u.filename = :name"
            ),
            {"user_id": user_id, "name": Path(filename).name},
        )
        return result.scalar_one() != 0

    def _resolve_lessonplan_path(
        self,
        filename: str,
        user_id: int,
        upload_id: int | None = None,
    ) -> Path:
        safe_name = Path(filename).name
        candidates = [
            Path(STATIC_UPLOADS_DIR) / str(user_id) / safe_name,
            Path(LESSONPLAN_BASE_DIR) / str(user_id) / safe_name,
            Path(STATIC_UPLOADS_DIR) / safe_name,
            Path(LESSONPLAN_BASE_DIR) / safe_name,
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[0]

    def _is_user_scoped_lessonplan_path(
        self,
        path: Path,
        user_id: int,
    ) -> bool:
        user_dir = str(user_id)
        return path.parent in {
            Path(STATIC_UPLOADS_DIR) / user_dir,
            Path(LESSONPLAN_BASE_DIR) / user_dir,
        }

    async def _remove_user_upload_files(
        self,
        user_id: int,
        reports: list[AnalysisReport],
    ) -> int:
        """사용자의 lessonplan 및 대시보드 업로드 파일을 삭제한다."""
        removed = await self._remove_unreferenced_lessonplans(reports)

        # Per-user subdirectory cleanup: shutil.rmtree
        for base in [
            Path(LESSONPLAN_BASE_DIR),
            Path(STATIC_UPLOADS_DIR),
            Path(SIMULATION_REPORTS_DIR),
            Path(settings.SIM_PICTURES_DIR),  # 제시 그림 (#508)
        ]:
            user_dir = base / str(user_id)
            if user_dir.is_dir():
                try:
                    count = sum(1 for f in user_dir.rglob("*") if f.is_file())
                    shutil.rmtree(user_dir, ignore_errors=True)
                    removed += count
                    logger.info(
                        "사용자 디렉토리 삭제: %s (%d 파일)",
                        user_dir,
                        count,
                    )
                except Exception as exc:
                    logger.warning(
                        "사용자 디렉토리 삭제 실패: path=%s, err=%s",
                        user_dir,
                        exc,
                    )
        return removed
