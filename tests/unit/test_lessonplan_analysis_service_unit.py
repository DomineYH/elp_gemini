"""
LessonPlanAnalysisService 단위 테스트
Phase 3에서 구현된 수업 지도안 분석 기능 검증
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.services.file_search_service import RubricStoreNotFound
from app.services.lessonplan_analysis_service import LessonPlanAnalysisService

# #439: 저장 전 검사를 통과하는 1~5절 제목 본문
VALID_SECTIONS = "".join(f"## {n}. 절\n\n본문\n\n" for n in range(1, 6))
# #449: 검색 근거가 있는 1패스 응답
GROUNDED_PASS1 = SimpleNamespace(
    text="지도안 원문",
    candidates=[
        SimpleNamespace(
            grounding_metadata=SimpleNamespace(grounding_chunks=[object()])
        )
    ],
)


def _indexed_upload(original_filename="plan.pdf"):
    # 분석은 색인된 업로드 행이 있어야 진행한다 (#468)
    return SimpleNamespace(
        id=1,
        filename="u_plan.pdf",
        original_filename=original_filename,
        fs_document_id="documents/d",
        fs_store_id="fileSearchStores/user123",
        user_id=123,
    )


class TestLessonPlanAnalysisService:
    """
    LessonPlanAnalysisService 테스트
    """

    @pytest.fixture
    def mock_db(self):
        """Mock AsyncSession"""
        db = AsyncMock()
        # Configure db.execute() to return a mock result whose
        # scalar_one_or_none() returns None by default (no rows).
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=mock_result)
        return db

    @pytest.fixture
    def service(self, mock_db):
        """Service 인스턴스 생성"""
        with patch("app.services.lessonplan_analysis_service" ".genai.Client"):
            return LessonPlanAnalysisService(mock_db)

    @pytest.mark.asyncio
    async def test_get_store_ids_success(self, service):
        """
        Store 조회 성공 - 행의 스토어 id + get_rubric_store_id()
        """
        service.file_search_service.store_exists = Mock(return_value=True)
        service.file_search_service.get_rubric_store_id = Mock(
            return_value="fileSearchStores/rubric"
        )

        # When
        result = await service._get_store_ids("fileSearchStores/user123")

        # Then
        assert result == ["fileSearchStores/user123", "fileSearchStores/rubric"]

    @pytest.mark.asyncio
    async def test_get_store_ids_not_found(self, service):
        """
        평가기준 스토어가 없으면 빈 리스트 반환
        """
        service.file_search_service.store_exists = Mock(return_value=True)
        service.file_search_service.get_rubric_store_id = Mock(
            side_effect=RubricStoreNotFound("rubricstore를 찾을 수 없습니다")
        )

        # When
        result = await service._get_store_ids("fileSearchStores/user123")

        # Then
        assert result == []

    @pytest.mark.asyncio
    async def test_get_store_ids_does_not_swallow_other_value_errors(
        self, service
    ):
        """
        SDK 응답 파싱 오류(ValueError)는 '평가기준 스토어 없음'이 아니다
        """
        service.file_search_service.store_exists = Mock(return_value=True)
        service.file_search_service.get_rubric_store_id = Mock(
            side_effect=ValueError("응답을 읽지 못했다")
        )

        with pytest.raises(ValueError, match="응답을 읽지 못했다"):
            await service._get_store_ids("fileSearchStores/user123")

    def test_build_analysis_prompt(self, service):
        """
        프롬프트 구성 확인
        """
        # Given
        system_prompt = "수업 지도안 평가 시스템 프롬프트"

        # When
        result = service._build_analysis_prompt(system_prompt)

        # Then: 스토어 이름 대신 역할 이름만 (#174)
        assert system_prompt in result
        assert "평가기준 문서" in result
        assert "수업 지도안" in result
        assert "fileSearchStores/" not in result
        assert "rubricstore" not in result
        assert "5개 항목" in result
        assert "교육과정 목표" in result
        assert "내용 체계" in result
        assert "교수·학습 방법" in result
        assert "평가 방향" in result
        assert "개선 및 보완" in result

    def test_build_analysis_prompt_omits_model_name(self, service):
        """프롬프트에서 모델 이름이 더 이상 치환/포함되지 않는다."""
        # Given: 템플릿에 {model_name} 플레이스홀더가 그대로 남아 있는
        #         경우에도 치환되지 않고, 동시에 빌더가 self.model_name 을
        #         본문에 끼워넣지도 않아야 한다.
        system_prompt = (
            "수업 지도안 평가 시스템 프롬프트\n" "분석 모델: {model_name}"
        )

        # When
        result = service._build_analysis_prompt(system_prompt)

        # Then: 실제 모델 식별자(self.model_name)는 본문에 등장하지 않는다
        assert service.model_name not in result
        # 그리고 {model_name} 플레이스홀더도 치환되지 않은 채 그대로다
        #  (이 줄은 prompt.md 에서 삭제되었지만, 빌더 단위로는 input string 의
        #   해당 토큰을 더 이상 치환하지 않음을 보장하기 위한 검사)
        assert "{model_name}" in result

    def test_extract_citations_success(self, service):
        """
        Citation 추출 성공
        """
        # Mock response with grounding_metadata
        mock_chunk = Mock()
        mock_chunk.retrieved_context = Mock()
        mock_chunk.retrieved_context.uri = "file://doc1"
        mock_chunk.retrieved_context.title = "평가기준1"

        mock_grounding = Mock()
        mock_grounding.grounding_chunks = [mock_chunk]

        mock_candidate = Mock()
        mock_candidate.grounding_metadata = mock_grounding

        mock_response = Mock()
        mock_response.candidates = [mock_candidate]

        # When
        result = service._extract_citations(mock_response)

        # Then
        assert "grounding_chunks" in result
        assert len(result["grounding_chunks"]) == 1
        assert result["grounding_chunks"][0]["uri"] == "file://doc1"
        assert result["grounding_chunks"][0]["title"] == "평가기준1"

    def test_extract_citations_no_grounding(self, service):
        """
        Grounding 없을 시 빈 딕셔너리 반환
        """
        # Mock response without grounding_metadata
        mock_response = Mock()
        mock_response.candidates = []

        # When
        result = service._extract_citations(mock_response)

        # Then
        assert "grounding_chunks" in result
        assert len(result["grounding_chunks"]) == 0

    @pytest.mark.asyncio
    async def test_analyze_lesson_plan_success(self, service):
        """
        전체 프로세스 성공
        """
        # Mock _get_store_ids
        service._get_store_ids = AsyncMock(
            return_value=["fileSearchStores/rubric", "fileSearchStores/user123"]
        )

        # Mock prompt_loader
        service.prompt_loader.get_prompt = Mock(
            return_value="분석 시스템 프롬프트"
        )

        # Mock Gemini API
        mock_response = Mock()
        mock_response.text = (
            "# 📚 수업 지도안 평가 보고서\n\n...\n" + VALID_SECTIONS
        )
        mock_response.candidates = []
        service.client.models.generate_content = Mock(
            side_effect=[GROUNDED_PASS1, mock_response]
        )

        # 색인된 최신 업로드 + 중복 보고서 없음 (#468)
        service._find_existing_report_for_latest_upload = AsyncMock(
            return_value=(_indexed_upload(), None)
        )
        # 보고서 저장 모킹 — 파일 시스템 회피
        service.report_storage.save_report = Mock(
            return_value={
                "filename": "report.md",
                "file_path": "/tmp/report.md",
            }
        )

        # When: 활성 평가기준 필터 패치 (NO_ACTIVE_CRITERIA 조기 반환 회피)
        with patch(
            "app.services.criteria_vector_service"
            ".CriteriaVectorService.active_stable_id_filter",
            new=AsyncMock(return_value='stable_id="X"'),
        ):
            result = await service.analyze_lesson_plan(
                session_id=1, user_id=123
            )

        # Then
        assert result["success"] is True
        assert "report" in result
        assert "수업 지도안 평가 보고서" in result["report"]
        assert "citations" in result
        assert "latency_ms" in result

    @pytest.mark.asyncio
    async def test_analyze_lesson_plan_no_stores(self, service):
        """
        Store 없을 시 에러 반환
        """
        # Mock _get_store_ids - 빈 리스트 반환
        service._get_store_ids = AsyncMock(return_value=[])
        # 업로드 행 없음 (#468)
        service._find_existing_report_for_latest_upload = AsyncMock(
            return_value=(None, None)
        )

        # When
        result = await service.analyze_lesson_plan(session_id=1, user_id=123)

        # Then
        assert result["success"] is False
        assert "error" in result
        assert "분석할 문서가 없습니다" in result["error"]

    @pytest.mark.asyncio
    async def test_analyze_lesson_plan_timeout(self, service):
        """
        타임아웃 발생 시 에러 반환

        실제 await 지점(_get_store_ids)이 asyncio.timeout 마감보다
        오래 걸리면 '시간 초과' 에러를 반환한다. 단위 테스트가 180초를
        실제로 기다리지 않도록 모듈의 asyncio.timeout 마감만 짧게 압축해
        실제 타임아웃 경로를 그대로 검증한다.
        """
        # 최신 업로드 존재 가정 → no-document 조기 반환을 건너뛰고
        # _get_store_ids(실제 await 지점)까지 제어가 도달하도록 한다.
        service._find_existing_report_for_latest_upload = AsyncMock(
            return_value=(
                Mock(
                    fs_document_id="documents/test",
                    fs_store_id="fileSearchStores/test",
                ),
                None,
            )
        )

        # _get_store_ids - 마감을 초과하는 지연
        async def slow_store_ids(*args, **kwargs):
            await asyncio.sleep(5)
            return []

        service._get_store_ids = slow_store_ids

        # When: 180초 마감을 50ms로 압축 (실제 asyncio.timeout 경로 검증)
        real_timeout = asyncio.timeout
        with patch(
            "app.services.lessonplan_analysis_service.asyncio.timeout",
            side_effect=lambda _seconds: real_timeout(0.05),
        ):
            result = await service.analyze_lesson_plan(
                session_id=1, user_id=123
            )

        # Then
        assert result["success"] is False
        assert "error" in result
        assert "시간 초과" in result["error"]

    def test_post_process_strips_emojis(self, service):
        """
        Gemini가 이모지를 포함한 보고서를 반환해도 후처리 단계에서
        모두 제거된다.
        """
        raw = (
            "# 📑 수업 지도안 평가 보고서\n\n"
            "## 1️⃣ 교육과정 목표 및 성격과의 부합\n\n"
            "### 📊 평가 등급: 상\n\n"
            "**💡 분석 내용**\n본문\n\n"
            "**✅ 강점**\n- 좋음\n\n"
            "**🔧 개선점**\n- 보완\n"
        )

        processed = service._post_process_report(raw)

        # 보고서 본문에 어떤 이모지도 남아 있어서는 안 된다
        for emoji_char in [
            "📑",
            "1️⃣",
            "📊",
            "💡",
            "✅",
            "🔧",
            "🔎",
            "🚀",
            "📝",
            "✨",
            "⚡️",
            "📚",
            "🔍",
            "📌",
            "📏",
            "📂",
        ]:
            assert (
                emoji_char not in processed
            ), f"이모지 '{emoji_char}' 가 후처리 후에도 남아있음"

        # 헤더 구조와 한글 본문은 보존
        assert "수업 지도안 평가 보고서" in processed
        assert "교육과정 목표 및 성격과의 부합" in processed
        assert "평가 등급: 상" in processed
        assert "강점" in processed

    def test_post_process_strips_stray_model_line(self, service):
        """LLM 이 학습된 양식으로 `**분석 모델**:` 줄을 출력해도
        후처리가 제거한다."""
        raw = (
            "# 수업 지도안 평가 보고서\n\n"
            "> **분석 개요**\n"
            "> - **분석 일시**: 2026-05-27 12:34\n"
            "> - **분석 모델**: gemini-2.5-flash\n"
            "\n"
            "## 1. 교육과정 목표 및 성격과의 부합\n"
            "본문\n"
        )

        processed = service._post_process_report(raw)

        # 모델명 줄이 제거된다
        assert "**분석 모델**" not in processed
        assert "gemini-2.5-flash" not in processed
        # 인접한 다른 헤더 라인은 보존
        assert "**분석 개요**" in processed
        assert "**분석 일시**" in processed
        # 모델이 적은 일시는 서버 시각으로 교체된다 (#172)
        assert "2026-05-27 12:34" not in processed
        assert "## 1. 교육과정 목표 및 성격과의 부합" in processed

    def test_post_process_injects_server_kst_analysis_date(self, service):
        """템플릿 자리표시자 `[YYYY-MM-DD HH:MM]`을 서버 KST 시각으로
        채운다 (#172)."""
        import re
        from datetime import datetime, timedelta, timezone

        raw = (
            "# 수업 지도안 평가 보고서\n\n"
            "> **분석 개요**\n"
            "> - **분석 일시**: [YYYY-MM-DD HH:MM]\n"
            "\n"
            "## 1. 본문\n"
        )

        processed = service._post_process_report(raw)

        match = re.search(
            r"^> - \*\*분석 일시\*\*: (\d{4}-\d{2}-\d{2}) \d{2}:\d{2}$",
            processed,
            flags=re.MULTILINE,
        )
        assert match, processed
        assert "[YYYY" not in processed
        today_kst = datetime.now(timezone(timedelta(hours=9))).strftime(
            "%Y-%m-%d"
        )
        assert match.group(1) == today_kst

    def test_post_process_leaves_vector_search_section_alone(self, service):
        """#535: 빈 'Vector Search 참고 자료' 절 뒤의 절을 목록으로 바꾸지 않는다."""
        sentence = "학습 목표를 수업 전에 학생과 함께 확인하는 활동을 넣습니다."
        body = (
            "## 5. 개선 및 보완을 위한 제안\n\n"
            "### Vector Search 참고 자료\n\n"
            "### 우선 실행 체크리스트\n"
            + " ".join([sentence] * 9)
            + "\n\n## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
        )

        processed = service._post_process_report(
            body + "- 모델.pdf\n",
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == body + "- 기준.pdf\n- 수업안.pdf\n"

    def test_post_process_preserves_emojis_in_blockquote_citations(
        self, service
    ):
        """
        수업지도안 인용 블록(>) 안의 이모지는 원본 문서의 일부이므로 보존하고,
        블록 외부의 템플릿 이모지만 제거한다.
        """
        raw = (
            "## 1. 교육과정 목표 및 성격과의 부합\n\n"
            "**근거**\n"
            "> **평가기준**: 교육과정 부합성\n"
            '> **수업지도안**: "활동지에 ✅ 표시 후 제출"\n\n'
            "**개선점**\n"
            "- 시간 배분 ⚡ 검토\n"
        )

        processed = service._post_process_report(raw)

        # 인용 블록 내부의 ✅ 는 원본 문서 인용이므로 반드시 보존
        assert "✅ 표시 후 제출" in processed
        # 블록 외부(개선점 본문) 의 이모지는 제거
        assert "⚡" not in processed
        # 헤더와 본문 텍스트는 보존
        assert "## 1. 교육과정 목표 및 성격과의 부합" in processed
        assert "시간 배분" in processed

    def test_post_process_preserves_nested_indentation_in_proposals(
        self, service
    ):
        """
        '구체적 제안' 섹션의 nested bullet 들여쓰기가 보존되어 마크다운
        목록 계층이 깨지지 않는다.
        """
        raw = (
            "## 5. 개선 및 보완을 위한 제안\n\n"
            "**구체적 제안**\n\n"
            "1. **[비계 설정의 구체화]**\n"
            "   - 의사코드를 사전 자료로 제공\n"
            "   - 학습 부진 학생의 중도 포기 방지\n"
        )

        processed = service._post_process_report(raw)

        # 3칸 들여쓰기가 그대로 유지되어 nested bullet 으로 렌더링 가능
        assert "   - 의사코드를 사전 자료로 제공" in processed
        assert "   - 학습 부진 학생의 중도 포기 방지" in processed

    def test_post_process_sanitizes_non_citation_blockquotes(self, service):
        """
        '> **수업지도안**:' 가 아닌 블록 인용 라인(분석 개요, 평가기준
        라벨 등)은 살균된다. 실제 사용자 인용만 verbatim 보존.
        """
        raw = (
            "> **분석 개요**\n"
            "> - **분석 모델**: 📑gemini\n\n"
            "## 1. 교육과정 부합성\n\n"
            "**근거**\n"
            "> **평가기준**: ✅ 교육과정 부합성\n"
            '> **수업지도안**: "활동지에 ✅ 표시 후 제출"\n'
        )

        processed = service._post_process_report(raw)

        # 분석 개요 블록(인용 아님): 이모지 제거됨
        assert "📑" not in processed
        # 평가기준 라벨 라인(인용 아님): 이모지 제거됨
        # 해당 라인은 "> **평가기준**: 교육과정 부합성" 으로 살균되어야 함
        assert "**평가기준**: 교육과정 부합성" in processed
        # 수업지도안 인용 라인(실제 인용): 이모지 보존
        assert "활동지에 ✅ 표시 후 제출" in processed

    def test_post_process_preserves_multiline_citation_block(self, service):
        """
        수업지도안 인용이 여러 줄에 걸쳐 있을 때, 라벨 라인 + 후속 continuation
        라인 모두 verbatim 보존되어 사용자 문서 이모지가 살아남는다.
        """
        raw = (
            "**근거**\n"
            "> **평가기준**: 부합성\n"
            '> **수업지도안**: "활동지에\n'
            "> ✅ 표시 후\n"
            '> 🚀 제출하기"\n\n'
            "**개선점**\n"
            "- ⚡ 검토 필요\n"
        )

        processed = service._post_process_report(raw)

        # 인용 블록의 모든 라인 보존 (✅, 🚀 모두)
        assert "✅ 표시 후" in processed
        assert "🚀 제출하기" in processed
        # 평가기준 라벨 라인은 살균 (이 라인엔 이모지 없으므로 변동 없음)
        assert "**평가기준**: 부합성" in processed
        # 인용 외부의 ⚡ 는 제거
        assert "⚡" not in processed

    def test_post_process_exits_citation_on_new_label(self, service):
        """
        수업지도안 인용 후 다른 라벨('> **개선**:' 등) 이 나오면 그 라인부터는
        살균이 다시 적용된다 (인용 모드 종료).
        """
        raw = (
            "**근거**\n"
            '> **수업지도안**: "원본 ✅ 내용"\n'
            '> **추가**: "이건 인용 아님 ⚡"\n'
        )

        processed = service._post_process_report(raw)

        # 수업지도안 라인의 ✅ 는 보존
        assert "원본 ✅ 내용" in processed
        # 새 라벨 라인의 ⚡ 는 제거 (인용 모드 종료)
        assert "⚡" not in processed

    def test_post_process_preserves_emoji_decorated_citation_label(
        self, service
    ):
        """
        모델이 인용 라벨을 이모지로 장식한 경우(예: '> **📄 수업지도안**:') 에도
        인용 모드에 진입하여 인용 본문의 사용자 이모지를 보존한다.
        """
        raw = (
            "**근거**\n"
            '> **📄 수업지도안**: "활동지에 ✅ 표시 후 제출"\n\n'
            "**개선점**\n"
            "- ⚡ 검토 필요\n"
        )

        processed = service._post_process_report(raw)

        # 인용 본문의 ✅ 는 보존
        assert "활동지에 ✅ 표시 후 제출" in processed
        # 외부 ⚡ 는 제거
        assert "⚡" not in processed
        # 라벨의 장식 이모지는 살균되지 않음 — 라인 전체가 verbatim 보존됨
        # (라벨 자체에서 📄 가 사라지더라도 OK; 핵심은 인용 본문 ✅ 보존)

    def test_post_process_recognizes_decorated_citation_with_continuation(
        self, service
    ):
        """
        장식된 인용 라벨 + 다중 라인 인용도 함께 작동: 라벨 장식이 있어도
        continuation 라인까지 verbatim 보존된다.
        """
        raw = (
            '> **📄 수업지도안**: "활동지에\n'
            "> ✅ 표시\n"
            '> 후 제출"\n\n'
            "**개선점**\n"
            "- ⚡ 검토\n"
        )

        processed = service._post_process_report(raw)

        # 인용 블록의 모든 라인 verbatim 보존
        assert "✅ 표시" in processed
        # 외부 ⚡ 제거
        assert "⚡" not in processed

    def test_post_process_recognizes_spaced_citation_label(self, service):
        """
        '수업 지도안' (띄어쓴 형태) 라벨도 인용으로 인식한다 — prompt/UI 에서
        실제로 사용되는 자연스러운 표기.
        """
        raw = (
            "**근거**\n"
            '> **수업 지도안**: "활동지에 ✅ 표시 후 제출"\n\n'
            "**개선점**\n"
            "- ⚡ 검토 필요\n"
        )

        processed = service._post_process_report(raw)

        # 띄어쓴 라벨의 인용 본문도 ✅ 보존
        assert "활동지에 ✅ 표시 후 제출" in processed
        # 외부 ⚡ 제거
        assert "⚡" not in processed

    def test_post_process_recognizes_decorated_spaced_citation_label(
        self, service
    ):
        """
        장식 + 띄어쓰기 결합('> **📄 수업 지도안**:') 도 인용으로 인식.
        """
        raw = '> **📄 수업 지도안**: "문서 본문 ✅"\n\n' "- ⚡ 외부\n"

        processed = service._post_process_report(raw)

        assert "문서 본문 ✅" in processed
        assert "⚡" not in processed

    def test_post_process_keeps_bold_lines_inside_citation_block(self, service):
        """
        다중 라인 인용 본문 안에 굵은 텍스트(`> **준비물**`) 가 있어도
        인용 모드를 종료하지 않고 verbatim 보존한다. 새 라벨은 콜론
        형태(`> **라벨**:`) 로만 인식.
        """
        raw = (
            "**근거**\n"
            '> **수업지도안**: "활동 흐름은 다음과 같다\n'
            "> **준비물** ✅: 색종이, 풀, 활동지\n"
            '> **유의사항** 🚀: 모둠별 협력"\n\n'
            "**개선점**\n"
            "- ⚡ 외부\n"
        )

        processed = service._post_process_report(raw)

        # 인용 본문의 굵은 라인들도 verbatim 보존 (✅, 🚀 모두)
        assert "**준비물** ✅" in processed
        assert "**유의사항** 🚀" in processed
        # 외부 ⚡ 는 제거
        assert "⚡" not in processed

    def test_post_process_exits_citation_only_on_label_with_colon(
        self, service
    ):
        """
        인용 모드는 콜론 형태의 새 라벨('> **<라벨>**:') 을 만났을
        때만 종료된다. 콜론 없는 굵은 블록인용은 continuation 으로
        간주.
        """
        raw = (
            '> **수업지도안**: "본문 1\n'
            "> **소제목**\n"
            '> 본문 2 ✅"\n'
            "> **다음 라벨**: 새 콘텐츠 ⚡\n"
        )

        processed = service._post_process_report(raw)

        # 인용 안의 굵은 줄 + 본문 보존
        assert "**소제목**" in processed
        assert "본문 2 ✅" in processed
        # 콜론 형태의 새 라벨 라인부터는 살균
        assert "⚡" not in processed

    def test_post_process_normalizes_multiline_bold_label_after_emoji(
        self, service
    ):
        """
        모델이 굵은 라벨을 여러 줄에 걸쳐 출력해도, 이모지 제거 후 잔여 공백이
        흡수되어 strong-emphasis 가 유지된다.
        """
        raw = "**🚀 분석\n" "내용**\n\n" "본문 텍스트\n"

        processed = service._post_process_report(raw)

        # 멀티라인 굵은 영역의 잔여 공백 정리:
        # '** 분석\n내용**' → '**분석\n내용**'
        # (이모지 제거 후 strip 이 양 끝에 적용됨)
        assert "**분석\n내용**" in processed
        # 잘못된 단독 opener('** 분석') 부재
        assert "** 분석" not in processed

    def test_post_process_normalizes_multiline_bold_at_end(self, service):
        """
        굵은 영역의 닫는 마커가 다음 줄에 나오는 경우도 정상 처리.
        """
        raw = "**foo\n" "bar ✅**\n"

        processed = service._post_process_report(raw)

        # 닫는 마커 앞 잔여 공백 흡수: '**foo\nbar **' → '**foo\nbar**'
        assert "**foo\nbar**" in processed
        assert "bar **" not in processed

    def test_post_process_preserves_citation_emojis_with_buffered_sanitization(
        self, service
    ):
        """
        버퍼링 변경 후에도 인용 블록의 이모지는 그대로 보존된다 (회귀 가드).
        """
        raw = (
            "**근거**\n"
            '> **수업 지도안**: "활동지에 ✅ 표시"\n\n'
            "**개선점**\n"
            "- ⚡ 검토\n"
        )

        processed = service._post_process_report(raw)

        assert "✅ 표시" in processed
        assert "⚡" not in processed
        assert "**근거**" in processed
        assert "**개선점**" in processed

    def test_post_process_does_not_let_unclosed_bold_consume_next_header(
        self, service
    ):
        """
        모델이 굵은 마커를 닫지 않은 채 다음 섹션으로 넘어가면, 빈 줄(단락 경계)
        에서 살균을 분리하여 다음 섹션 헤더를 침범하지 않게 한다.
        """
        raw = "**강점\n" "\n" "**개선점**\n"

        processed = service._post_process_report(raw)

        # 다음 단락의 굵은 헤더가 보존되어야 함
        assert "**개선점**" in processed
        # 단락 경계(빈 줄) 가 보존되어야 함
        assert "\n\n" in processed
        # 닫히지 않은 첫 줄이 다음 섹션과 합쳐지면 안 됨
        assert "**강점**개선점**" not in processed

    def test_post_process_does_not_collapse_blank_line_between_sections(
        self, service
    ):
        """
        섹션 간 빈 줄이 살균 과정에서 사라지지 않는다 (단락 경계 보존).
        """
        raw = "**🚀 첫 섹션**\n" "\n" "**✅ 두 번째 섹션**\n"

        processed = service._post_process_report(raw)

        # 두 굵은 라벨 모두 정상 유지
        assert "**첫 섹션**" in processed
        assert "**두 번째 섹션**" in processed
        # 빈 줄 보존
        assert "\n\n" in processed

    def test_post_process_replaces_file_search_section(self, service):
        """LLM 이 생성한 `### File Search 참고 문서` 본문이 서버
        렌더로 교체된다."""
        raw = (
            "## 종합 평가\n\n"
            "요약 본문\n\n"
            "### File Search 참고 문서\n"
            "- LLM 이 적은 임의의 문서 제목\n"
            "- 또 다른 임의 항목\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["정보 교육과정 평가기준"],
            lessonplan_original_filename="수업안.pdf",
        )

        # 서버 렌더 항목이 등장한다
        assert "- 정보 교육과정 평가기준" in processed
        assert "- 수업안.pdf" in processed
        # LLM 이 적은 임의 항목은 사라진다
        assert "LLM 이 적은 임의의 문서 제목" not in processed
        assert "또 다른 임의 항목" not in processed
        # 헤더는 보존된다
        assert "### File Search 참고 문서" in processed
        # 이전 섹션도 보존
        assert "## 종합 평가" in processed
        assert "요약 본문" in processed

    def test_post_process_appends_file_search_section_when_missing(
        self, service
    ):
        """보고서에 섹션이 없으면 끝에 부착한다."""
        raw = "## 종합 평가\n\n" "요약 본문\n"

        processed = service._post_process_report(
            raw,
            criteria_aliases=["A 기준"],
            lessonplan_original_filename="lesson.pdf",
        )

        assert "### File Search 참고 문서" in processed
        assert "- A 기준" in processed
        assert "- lesson.pdf" in processed
        # 부착되어도 이전 본문은 보존
        assert "## 종합 평가" in processed

    def test_post_process_keeps_reference_names_unsanitized(self, service):
        """#528: 참고 문서 이름은 살균을 거치지 않고, 본문 살균은 그대로다."""
        name = "\U0001f4da 자료  ✅.pdf"  # 이모지와 공백 2칸
        raw = "## 종합 \U0001f4da 평가\n\n본문  두 칸\n"

        processed = service._post_process_report(
            raw,
            criteria_aliases=["a  b"],
            lessonplan_original_filename=name,
        )

        assert processed.endswith(
            f"### File Search 참고 문서\n- a  b\n- {name}\n"
        )
        assert processed.startswith("## 종합 평가\n\n본문 두 칸\n")

    def test_post_process_replaces_decorated_section_and_keeps_next(
        self, service
    ):
        """#528: 살균 뒤에 교체해도 이모지 붙은 절 제목을 찾고 뒤 절을 남긴다."""
        raw = (
            "## 종합 평가\n\n"
            "### \U0001f4da File Search 참고 문서\n"
            "- 모델이 쓴 줄\n\n"
            "### 다음 절\n끝\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=[],
            lessonplan_original_filename="[x] 수업안.pdf",
        )

        assert processed == (
            "## 종합 평가\n\n"
            "### File Search 참고 문서\n"
            "- \\[x\\] 수업안.pdf\n\n"
            "### 다음 절\n끝\n"
        )

    def test_post_process_unbalanced_bold_in_model_refs_keeps_next(
        self, service
    ):
        """#528: 모델 목록의 짝 없는 ** 가 뒤 절을 지우지 않는다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 평가기준.pdf **\n"
            "### 다음 절\n"
            "**보존 제목**\n"
            "보존할 문장\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 다음 절\n"
            "**보존 제목**\n"
            "보존할 문장\n"
        )

    @pytest.mark.parametrize(
        ("body_line", "lessonplan", "listed"),
        [
            # 살균이 본문에 옛 표식 글자를 만든다 (532r4 #1)
            ("@@FILE-\U0001f4daSEARCH-REFS@@", "수업안.pdf", "수업안.pdf"),
            # 본문에 옛 표식 글자 그대로, 이모지 지도안 이름 (532r4 #1)
            (
                "@@FILE-SEARCH-REFS@@",
                "\U0001f4da 자료  \u2705.pdf",
                "\U0001f4da 자료  \u2705.pdf",
            ),
        ],
    )
    def test_post_process_marker_like_body_keeps_list_in_section(
        self, service, body_line, lessonplan, listed
    ):
        """#528: 본문의 표식 비슷한 글자와 무관하게 목록은 참고 문서 절에 들어간다."""
        raw = (
            f"## 종합 평가\n{body_line}\n\n"
            "### File Search 참고 문서\n- 모델.pdf\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename=lessonplan,
        )

        # 본문 줄은 25dd7f3 처럼 살균만 된다
        assert processed == (
            "## 종합 평가\n@@FILE-SEARCH-REFS@@\n\n"
            f"### File Search 참고 문서\n- 기준.pdf\n- {listed}\n"
        )

    def test_post_process_emoji_after_refs_title_keeps_next(self, service):
        """#535: 제목 뒤에 이모지가 붙어도 모델 목록을 빼고 뒤 절을 남긴다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서 \U0001f4da\n"
            "- 평가기준.pdf **\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    def test_post_process_empty_model_refs_keeps_next(self, service):
        """#535: 모델 목록이 비어 있어도 바로 뒤 절을 지우지 않는다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    def test_post_process_emoji_before_refs_heading_keeps_next(self, service):
        """#528: 제목 앞 이모지와 짝 없는 ** 가 있어도 뒤 절을 남긴다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "\U0001f4da ### File Search 참고 문서\n"
            "- 평가기준.pdf **\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        # 이모지만 지워 앞 공백 한 칸이 남는 것은 25dd7f3 그대로다
        assert processed == (
            "## 참고한 평가 기준\n\n"
            " ### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    def test_post_process_keeps_fenced_heading_example(self, service):
        """#528: 본문 코드 예시 속 제목은 그대로 두고 실제 절을 바꾼다."""
        example = (
            "### 보고서 작성 예시\n"
            "```markdown\n"
            "### File Search 참고 문서 (예시)\n"
            "- 자료.pdf\n"
            "```\n\n"
            "수업에 맞게 자료를 보완합니다.\n\n"
            "## 참고한 평가 기준\n\n"
        )
        raw = example + "### File Search 참고 문서\n- 모델 목록.pdf\n"

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            example + "### File Search 참고 문서\n- 기준.pdf\n- 수업안.pdf\n"
        )

    def test_post_process_takes_model_refs_out_before_closing_bold(
        self, service
    ):
        """#528: 굵은 표시 보정 전에 모델 목록을 빼야 뒤 절 라벨이 닫힌다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "**평가기준.pdf\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    @pytest.mark.parametrize(
        ("heading", "next_section"),
        [
            (
                "### File Search 참고 문서 \U0001f4da",
                "## 종합 평가\n전반적으로 학습 목표와 활동이 잘 연계되어 있습니다.\n",
            ),
            (
                "### File Search 참고 문서",
                "## 종합 평가\n전반적으로 학습 목표와 활동이 잘 연계되어 있습니다.\n",
            ),
            ("### File Search 참고 문서", "# 부록\n추가 자료를 적습니다.\n"),
        ],
    )
    def test_post_process_refs_section_ends_at_upper_heading(
        self, service, heading, next_section
    ):
        """#535: 참고 문서 절은 다음 #·## 제목에서도 끝난다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            f"{heading}\n"
            "- 평가기준.pdf\n\n"
            f"{next_section}"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            f"{next_section}"
        )

    def test_post_process_removes_repeated_refs_sections(self, service):
        """#535: 참고 문서 절이 두 번 나오면 하나만 남기고 뒤 절은 그대로 둔다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- a.pdf\n"
            "### File Search 참고 문서\n"
            "- 평가기준.pdf **\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    def test_post_process_replaces_indented_refs_heading(self, service):
        """#528: 앞 공백 3칸까지의 제목도 제자리에서 바꾼다."""
        raw = (
            "## 참고한 평가 기준\n\n"
            "  ### File Search 참고 문서\n"
            "- 평가기준.pdf **\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인\n"
            "- 학습 목표를 확인합니다.\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed.count("File Search 참고 문서") == 1
        assert processed.endswith(
            "File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n"
            "### 우선 실행 체크리스트\n"
            "**수업 전 확인**\n"
            "- 학습 목표를 확인합니다.\n"
        )

    def test_post_process_failure_never_returns_marker(
        self, service, monkeypatch
    ):
        """#528: 표식을 넣은 뒤 실패해도 반환값에 표식이 없다."""

        def boom(**_kwargs):
            raise RuntimeError("render failed")

        monkeypatch.setattr(
            service, "_render_file_search_references_section", boom
        )
        raw = "## 종합 평가\n\n### File Search 참고 문서\n- 모델 목록\n"

        processed = service._post_process_report(raw, criteria_aliases=[])

        assert processed == raw

    def test_post_process_failure_after_marker_never_returns_marker(
        self, service, monkeypatch
    ):
        """#528: 표식을 넣은 뒤 살균이 실패해도 반환값에 표식이 없다."""
        original = service._sanitize_report_lines
        calls = []

        def fail_first(report):
            calls.append(report)
            if len(calls) == 1:
                raise RuntimeError("sanitize failed")
            return original(report)

        monkeypatch.setattr(service, "_sanitize_report_lines", fail_first)
        raw = "## 종합 평가\n\n### File Search 참고 문서\n- 모델 목록\n"

        processed = service._post_process_report(
            raw, criteria_aliases=["기준.pdf"]
        )

        assert "@@FILE-SEARCH-REFS" in calls[0]
        assert "@@" not in processed
        assert processed == raw

    def test_post_process_renders_placeholder_without_names(self, service):
        """이름이 하나도 없으면 지금처럼 자리표시 문구를 적는다."""
        processed = service._post_process_report("## a\n", criteria_aliases=[])

        assert processed.endswith(
            "### File Search 참고 문서\n(표시할 항목이 없습니다)\n"
        )

    @pytest.mark.parametrize(
        "name",
        [
            "1_초등정보교육과정.pdf",
            "수업안.pdf",
            "정보 교육과정 평가기준",
            "1.평가기준.pdf",
            "지도안_(최종).pdf",
        ],
    )
    def test_render_file_search_references_keeps_ordinary_names(
        self, service, name
    ):
        """#528: 평범한 이름에는 역슬래시가 붙지 않는다."""
        assert (
            service._render_file_search_references_section(
                criteria_aliases=[name], lessonplan_original_filename=None
            )
            == f"- {name}"
        )

    def test_post_process_keeps_legacy_signature(self, service):
        """기존 호출 형태(인자 미제공)는 그대로 작동하여 회귀가 없다."""
        raw = (
            "## 종합 평가\n\n"
            "요약 본문\n\n"
            "### File Search 참고 문서\n"
            "- LLM 이 적은 임의 항목\n"
        )

        processed = service._post_process_report(raw)

        # 인자가 없으면 섹션 치환 단계가 건너뛰어진다 → LLM 출력 유지
        assert "LLM 이 적은 임의 항목" in processed

    @pytest.mark.asyncio
    async def test_collect_active_criteria_display_names_sorted(self, service):
        """active 항목들의 alias 가 activated_at desc, stable_id desc
        로 정렬되어 반환된다."""
        from app.schemas.alias_map import AliasMap, AliasMapEntry

        alias_map = AliasMap(
            schema_version=1,
            updated_at="2026-05-27T00:00:00Z",
            entries={
                "01OLDER": AliasMapEntry(
                    alias="구버전 기준",
                    status="active",
                    activated_at="2026-05-20T00:00:00Z",
                ),
                "01NEWER": AliasMapEntry(
                    alias="최신 기준",
                    status="active",
                    activated_at="2026-05-25T00:00:00Z",
                ),
                "01INACTIVE": AliasMapEntry(
                    alias="비활성",
                    status="uploaded",
                    activated_at=None,
                ),
            },
        )

        with patch(
            "app.services.criteria_alias_map_service"
            ".CriteriaAliasMapService.fetch",
            new=AsyncMock(return_value=("doc/name", alias_map)),
        ):
            names = await service._collect_active_criteria_display_names()

        assert names == ["최신 기준", "구버전 기준"]

    @staticmethod
    def _alias_map(*entries):
        """(stable_id, alias, activated_at 일) 로 active alias_map 을 만든다."""
        from app.schemas.alias_map import AliasMap, AliasMapEntry

        return AliasMap(
            schema_version=1,
            updated_at="2026-12-02T00:00:00Z",
            entries={
                stable_id: AliasMapEntry(
                    alias=alias,
                    status="active",
                    activated_at=f"2026-12-{day:02d}T00:00:00Z",
                )
                for stable_id, alias, day in entries
            },
        )

    @staticmethod
    async def _collect(service, alias_map):
        with patch(
            "app.services.criteria_alias_map_service"
            ".CriteriaAliasMapService.fetch",
            new=AsyncMock(return_value=("doc/name", alias_map)),
        ):
            return await service._collect_active_criteria_display_names()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("alias", [None, "", "   "])
    async def test_collect_active_criteria_display_names_title_fallback(
        self, service, mock_db, alias
    ):
        """#519: alias 가 없으면 DB 캐시의 제목(파일명)을 그대로 적는다."""
        mock_db.execute.return_value.all.return_value = [
            ("01NOALIAS", "1_초등정보교육과정.pdf")
        ]

        names = await self._collect(
            service, self._alias_map(("01NOALIAS", alias, 2))
        )

        assert service._render_file_search_references_section(
            criteria_aliases=names,
            lessonplan_original_filename="lessonplan_ko.pdf",
        ) == ("- 1_초등정보교육과정.pdf\n- lessonplan_ko.pdf")
        # 읽기 전용 조회 한 번, alias 가 없는 stable_id 만 묻는다
        assert mock_db.execute.await_count == 1
        stmt = mock_db.execute.await_args.args[0]
        assert stmt.is_select
        assert stmt.compile().params["stable_id_1"] == ["01NOALIAS"]

    @pytest.mark.asyncio
    async def test_collect_active_criteria_display_names_mixed_keeps_order(
        self, service, mock_db
    ):
        """#519: alias 있는 기준과 없는 기준이 activated_at 내림차순으로
        함께 나오고, alias 가 있으면 제목을 쓰지 않는다."""
        mock_db.execute.return_value.all.return_value = [
            ("01NEW", "1_초등정보교육과정.pdf"),
            ("01OLD", "쓰이지 않는 제목.pdf"),
        ]

        names = await self._collect(
            service,
            self._alias_map(
                ("01OLD", "2022 개정 정보과", 1), ("01NEW", None, 2)
            ),
        )

        assert names == ["1_초등정보교육과정.pdf", "2022 개정 정보과"]

    @pytest.mark.asyncio
    async def test_collect_active_criteria_display_names_no_db_when_aliased(
        self, service, mock_db
    ):
        """#519: alias 가 모두 있으면 DB 를 조회하지 않는다."""
        names = await self._collect(
            service, self._alias_map(("01A", "A 기준", 1))
        )

        assert names == ["A 기준"]
        mock_db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rows", [[], [("01NOTITLE", "")], [("01NOTITLE", None)]]
    )
    async def test_collect_active_criteria_display_names_skips_without_title(
        self, service, mock_db, caplog, rows
    ):
        """#519: alias 도 제목도 없으면 그 항목만 빼고 경고를 남긴다."""
        mock_db.execute.return_value.all.return_value = rows

        with caplog.at_level("WARNING"):
            names = await self._collect(
                service,
                self._alias_map(("01NOTITLE", None, 2), ("01OK", "정상", 1)),
            )

        assert names == ["정상"]
        assert [
            r.levelname
            for r in caplog.records
            if "stable_id=01NOTITLE" in r.message
        ] == ["WARNING"]

    @pytest.mark.asyncio
    async def test_collect_active_criteria_display_names_lookup_error(
        self, service, mock_db, caplog
    ):
        """#519: 제목 조회가 실패해도 예외 없이 나머지 목록을 돌려준다."""
        mock_db.execute.side_effect = RuntimeError("db down")

        with caplog.at_level("WARNING"):
            names = await self._collect(
                service,
                self._alias_map(("01NOALIAS", None, 2), ("01OK", "정상", 1)),
            )

        assert names == ["정상"]
        assert any(
            r.levelname == "WARNING" and "stable_id=01NOALIAS" in r.message
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_collect_active_criteria_display_names_fetch_failure(
        self, service
    ):
        """fetch 가 예외를 던지면 빈 리스트를 반환하고 예외를
        전파하지 않는다."""
        with patch(
            "app.services.criteria_alias_map_service"
            ".CriteriaAliasMapService.fetch",
            new=AsyncMock(side_effect=RuntimeError("network down")),
        ):
            names = await service._collect_active_criteria_display_names()

        assert names == []

    def test_render_file_search_references_full(self, service):
        """평가기준 alias + 수업지도안 파일명이 모두 있으면 항목 3개를
        반환한다."""
        rendered = service._render_file_search_references_section(
            criteria_aliases=["A 기준", "B 기준"],
            lessonplan_original_filename="우리반 수업계획.pdf",
        )
        assert rendered == ("- A 기준\n" "- B 기준\n" "- 우리반 수업계획.pdf")

    def test_render_file_search_references_only_criteria(self, service):
        """수업지도안 파일명이 없으면 평가기준만 표시한다."""
        rendered = service._render_file_search_references_section(
            criteria_aliases=["A 기준"],
            lessonplan_original_filename=None,
        )
        assert rendered == "- A 기준"

    def test_render_file_search_references_only_lessonplan(self, service):
        """평가기준 alias 가 비어도 수업지도안 파일명만 표시한다."""
        rendered = service._render_file_search_references_section(
            criteria_aliases=[],
            lessonplan_original_filename="lesson.pdf",
        )
        assert rendered == "- lesson.pdf"

    def test_render_file_search_references_empty(self, service):
        """둘 다 비면 placeholder 를 반환한다."""
        rendered = service._render_file_search_references_section(
            criteria_aliases=[],
            lessonplan_original_filename=None,
        )
        assert rendered == "(표시할 항목이 없습니다)"

    @pytest.mark.asyncio
    async def test_analyze_lesson_plan_writes_server_rendered_refs(
        self, service
    ):
        """분석 결과 보고서에 서버 렌더 참고 문서 섹션이 포함되고
        모델명은 노출되지 않는다."""
        from app.schemas.alias_map import AliasMap, AliasMapEntry

        service._get_store_ids = AsyncMock(
            return_value=["user-store", "rubric-store"]
        )
        service.prompt_loader.get_prompt = Mock(
            return_value="lesson_analysis prompt"
        )

        # active criteria filter & alias_map fetch
        with (
            patch(
                "app.services.criteria_vector_service"
                ".CriteriaVectorService.active_stable_id_filter",
                new=AsyncMock(return_value='stable_id="X"'),
            ),
            patch(
                "app.services.criteria_alias_map_service"
                ".CriteriaAliasMapService.fetch",
                new=AsyncMock(
                    return_value=(
                        "doc/name",
                        AliasMap(
                            schema_version=1,
                            updated_at="2026-05-27T00:00:00Z",
                            entries={
                                "01OK": AliasMapEntry(
                                    alias="정보 교육과정 평가기준",
                                    status="active",
                                    activated_at="2026-05-25T00:00:00Z",
                                ),
                            },
                        ),
                    )
                ),
            ),
        ):
            # Gemini 응답에 모델명 라인과 임의 참고문서 섹션 포함
            mock_response = Mock()
            mock_response.text = (
                "# 보고서\n\n"
                "> **분석 모델**: secret-internal-model\n\n"
                + VALID_SECTIONS
                + "## 종합 평가\n본문\n\n"
                "### File Search 참고 문서\n- 임의 항목\n"
            )
            mock_response.candidates = []
            service.client.models.generate_content = Mock(
                side_effect=[GROUNDED_PASS1, mock_response]
            )

            # 색인된 최신 업로드 + 중복 보고서 없음 (#468)
            service._find_existing_report_for_latest_upload = AsyncMock(
                return_value=(_indexed_upload("수업안.pdf"), None)
            )
            # 보고서 저장 모킹 — 파일 시스템 회피
            service.report_storage.save_report = Mock(
                return_value={
                    "filename": "report.md",
                    "file_path": "/tmp/report.md",
                }
            )

            result = await service.analyze_lesson_plan(
                session_id=1,
                user_id=123,
            )

        assert result["success"] is True
        report = result["report"]
        assert "정보 교육과정 평가기준" in report
        assert "수업안.pdf" in report
        assert "secret-internal-model" not in report
        assert "**분석 모델**" not in report
        assert "임의 항목" not in report

    def test_post_process_keeps_fenced_emoji_refs_heading_example(
        self, service
    ):
        """#535: 절 밖 코드 펜스 속 참고 문서 제목은 제목으로 보지 않는다."""
        raw = (
            "## 종합 평가\n"
            "잘 짜인 수업입니다.\n\n"
            "### 개선 제안의 출력 예시\n"
            "```markdown\n"
            "### File Search 참고 문서 \U0001f4da\n"
            "- 예시 자료.pdf\n"
            "```\n\n"
            "학생에게 자료를 고른 이유를 설명하게 합니다.\n\n"
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 모델 목록.pdf\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 종합 평가\n"
            "잘 짜인 수업입니다.\n\n"
            "### 개선 제안의 출력 예시\n"
            "```markdown\n"
            "### File Search 참고 문서\n"
            "- 예시 자료.pdf\n"
            "```\n\n"
            "학생에게 자료를 고른 이유를 설명하게 합니다.\n\n"
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n"
        )

    def test_post_process_keeps_fenced_heading_in_later_section(self, service):
        """#535: 참고 문서 절 뒤 부록의 코드 예시와 문장을 남긴다."""
        appendix = (
            "### 부록\n"
            "```markdown\n"
            "### File Search 참고 문서\n"
            "- 예시 자료.pdf\n"
            "```\n\n"
            "학생에게 자료를 고른 이유를 설명하게 합니다.\n"
        )
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 모델 목록.pdf\n\n" + appendix
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n" + appendix
        )

    def test_post_process_unclosed_fence_appends_refs_at_end(self, service):
        """#535: 닫히지 않은 펜스 뒤 제목은 보지 않고 서버 절을 끝에 붙인다."""
        raw = (
            "### 개선 제안\n"
            "~~~\n"
            "예시 코드\n\n"
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 모델 목록.pdf\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            raw + "\n\n### File Search 참고 문서\n- 기준.pdf\n- 수업안.pdf\n"
        )

    def test_post_process_keeps_indented_fence_in_list_item(self, service):
        """#535: 목록 항목 안에 들여쓴 코드 펜스 속 제목도 제목으로 보지 않는다."""
        appendix = (
            "### 부록\n\n"
            "1. **학습 자료 확인 예시**\n\n"
            "    ```markdown\n"
            "    ### File Search 참고 문서\n"
            "    - 예시.pdf\n"
            "    ```\n\n"
            "활동 뒤 학생에게 고른 자료의 근거를 설명하게 합니다.\n"
        )
        raw = (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 모델 목록.pdf\n\n" + appendix
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == (
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 기준.pdf\n- 수업안.pdf\n\n" + appendix
        )

    def test_post_process_one_line_backticks_do_not_open_fence(self, service):
        """#535: 한 줄 안에서 닫히는 백틱 줄은 펜스가 아니다."""
        raw = (
            "### 개선 제안\n"
            "```inline```\n\n"
            "## 참고한 평가 기준\n\n"
            "### File Search 참고 문서\n"
            "- 모델 목록.pdf\n"
        )

        processed = service._post_process_report(
            raw,
            criteria_aliases=["기준.pdf"],
            lessonplan_original_filename="수업안.pdf",
        )

        assert processed == raw.replace(
            "- 모델 목록.pdf\n", "- 기준.pdf\n- 수업안.pdf\n"
        )
