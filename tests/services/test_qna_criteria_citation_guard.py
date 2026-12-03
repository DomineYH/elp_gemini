# tests/services/test_qna_criteria_citation_guard.py
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.repositories.app_state_repository import (
    SYNC_STATE_OK,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, notice",
    [("needs_resync", "평가기준 동기화가 필요합니다."), (SYNC_STATE_OK, None)],
)
async def test_criteria_sync_notice_follows_sync_state(state, notice):
    from app.services.criteria_context_service import criteria_sync_notice

    app_state = AsyncMock()
    app_state.get = AsyncMock(return_value=state)

    assert await criteria_sync_notice(app_state) == notice


@pytest.mark.asyncio
async def test_qna_uses_only_user_store_when_criteria_sync_not_ok():
    from app.services.qna_service import QnAService

    db = AsyncMock()
    # 색인된 최신 업로드가 있다 (#468)
    db.execute.return_value.scalar_one_or_none = MagicMock(
        return_value=MagicMock(
            fs_document_id="documents/d", fs_store_id="fileSearchStores/user"
        )
    )
    client = MagicMock()
    response = MagicMock()
    response.text = "answer"
    response.candidates = []
    client.models.generate_content.return_value = response

    with (
        patch("app.services.qna_service.genai.Client", return_value=client),
        patch("app.services.qna_service.FileSearchService") as file_search_cls,
        patch(
            "app.services.criteria_context_service.criteria_sync_notice",
            new=AsyncMock(return_value="평가기준 동기화가 필요합니다."),
        ),
    ):
        file_search = file_search_cls.return_value
        file_search.get_rubric_store_id = MagicMock(
            side_effect=AssertionError("rubric store must not be used")
        )

        service = QnAService(db)
        service._get_session = AsyncMock(
            return_value=SimpleNamespace(id=1, user_id=7)
        )
        service.prompt_loader.get_prompt = MagicMock(return_value="system")
        service.get_conversation_history = AsyncMock(return_value=[])
        service._save_messages = AsyncMock()

        await service.ask_question(
            session_id=1,
            question="이 수업을 평가해줘",
            user_id=7,
            username="teacher",
        )

    config = client.models.generate_content.call_args.kwargs["config"]
    file_search_config = config.tools[0].file_search
    assert file_search_config.file_search_store_names == [
        "fileSearchStores/user"
    ]
    sent_contents = client.models.generate_content.call_args.kwargs["contents"]
    assert "평가기준 동기화가 필요합니다." in sent_contents
