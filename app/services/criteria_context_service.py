"""
QnA의 평가기준 보조
동기화 상태 안내와, 2패스 근거 청크가 가리키는 평가기준 찾기
"""

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.criteria import Criteria
from app.repositories.app_state_repository import (
    KEY_SYNC_STATE,
    SYNC_STATE_OK,
    AppStateRepository,
)
from app.services.file_search_service import _sanitize_display_name


async def criteria_sync_notice(
    app_state_repo: AppStateRepository,
) -> Optional[str]:
    """sync_state가 ok가 아니면 안내 문구, ok면 None (#469)."""
    state = await app_state_repo.get(KEY_SYNC_STATE)
    if state != SYNC_STATE_OK:
        return "평가기준 동기화가 필요합니다."
    return None


async def criteria_for_chunk_titles(
    db: AsyncSession, chunk_titles: list, stable_ids: list[str]
) -> list[dict[str, Any]]:
    """평가기준 도구만 준 호출의 근거 청크 제목 → 검색한 평가기준 [{id, title}] (#527).

    청크에는 stable_id가 없고 제목은 업로드 때 ASCII로 바뀐 파일명이다.
    후보는 그 호출의 필터에 든 stable_id의 기준뿐이다 (호출 뒤 DB 상태와 무관):
    그 이름이 청크 제목과 같은 기준을, 같은 것이 없으면 후보 전부를 돌려준다.
    """
    if not chunk_titles or not stable_ids:
        return []
    result = await db.execute(
        select(Criteria)
        .where(Criteria.stable_id.in_(stable_ids))
        .order_by(Criteria.id)
    )
    searched = list(result.scalars().all())
    matched = [
        c for c in searched if _sanitize_display_name(c.title) in chunk_titles
    ]
    return [
        {"id": c.id, "title": c.display_alias or c.title}
        for c in matched or searched
    ]
