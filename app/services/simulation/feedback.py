"""
시뮬레이션 피드백(가설): 입력 조립, 생성·캐시, Markdown 보고서 (PLAN 2.6)

생성은 세션당 한 번. feedback_json이 있으면 Gemini를 부르지 않는다.
"""

import asyncio
import dataclasses
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.simulation_session import SimulationSession
from app.services.report_storage_service import ReportStorageService
from app.services.simulation import (
    gemini,
    guidelines,
    lessonplan_source,
    pictures,
    session_service,
)
from app.services.simulation.errors import SimulationError
from app.services.simulation.llm_schemas import (
    FeedbackResult,
    FeedbackResultWithSupports,
)
from app.utils.text_sanitizer import strip_emojis

REPORTS_DIR = "app/static/reports"
TITLE = "# 수업 시뮬레이션 피드백(가설)"
DISCLAIMER = (
    "이 보고서는 학생 프로필을 조건으로 생성형 AI가 만든 시뮬레이션 반응에서 "
    "도출한 가설입니다. 실제 학생의 행동을 예측하거나 진단하지 않으며, "
    "지도안을 점검하는 참고 자료로만 사용하세요."
)
# 스토리 42: 섹션마다 붙이는 고정 안내
SECTION_NOTE = "이 섹션의 내용은 시뮬레이션에서 나온 가설이며 예측이 아닙니다."
NO_SUPPORTS = "이 피드백에는 개별 지원 항목이 없습니다."
# Markdown 에는 그림 주소·파일 이름 대신 이 문구만 적는다 (#510)
PICTURE_MARK = "(제시 그림 있음)"
TRANSITIONS = {
    "agree_advance": "전원 동의 후 전이",
    "skip": "교사 개입 전 전이(Skip)",
    "end": "수업 종료",
}
# 피드백 호출에 붙이는 세션의 최근 제시 그림 수 (#508)
PICTURE_CAP = 10


async def build_inputs(db: AsyncSession, session: SimulationSession) -> str:
    """지도안 전문 + 장면 + 페르소나 요약 + 전이 이력 + 대화록(seq 순)."""
    sid = session.id
    upload = await db.get(LessonPlanUpload, session.upload_id)
    phases = await session_service._phases(db, sid)
    personas = await session_service._personas(db, sid)
    utterances = await session_service._utterances(db, sid)
    names = {p.id: p.display_name for p in personas}
    phase_name = {p.idx: p.name for p in phases}

    plan_text = await asyncio.to_thread(lessonplan_source.extract_text, upload)
    lines = ["[지도안 전문]", plan_text, ""]
    lines.append("[장면]")
    for p in phases:
        minutes = f" ({p.minutes}분)" if p.minutes else ""
        lines.append(f"{p.idx + 1}. {p.name}{minutes}")
        for label, value in (
            ("지도안 발문", p.teacher_prompt),
            ("과업", p.task),
            ("자료", p.materials),
            ("유의점", p.cautions),
        ):
            if value:
                lines.append(f"   - {label}: {value}")

    lines += ["", "[학생 페르소나]"]
    for p in personas:
        profile = p.adapted_profile
        lines.append(
            f"- {p.display_name} ({p.adapted_level}): "
            f"{profile.get('behavior_summary', '')} "
            f"/ 강점: {', '.join(profile.get('strengths', []))} "
            f"/ 약점: {', '.join(profile.get('weaknesses', []))} "
            f"/ 지원 요구: {profile.get('support_needs', '')}"
        )

    lines += ["", "[장면 전이 이력]"]
    for u in utterances:
        kind = (u.structured or {}).get("type")
        if u.speaker_type == "system" and kind in TRANSITIONS:
            lines.append(
                f"- {phase_name.get(u.phase_idx, u.phase_idx)}: "
                f"{TRANSITIONS[kind]}"
            )

    lines += ["", "[대화록]"]
    for u in utterances:
        if u.speaker_type == "system":
            continue
        if u.speaker_type == "teacher":
            to = names.get(u.target_persona_id)
            speaker = f"교사({to + '에게' if to else '전체'}) #{u.seq}"
            content = u.content
            if pictures.of(u):
                # 첨부한 그림의 라벨 [제시 그림 #seq]와 같은 번호 (#508)
                content += f" (제시 그림 #{u.seq})"
        else:
            speaker = names[u.persona_id]
            content = (
                session_service.student_evidence(u)
                if u.structured
                else "(반응 생성 실패)"
            )
        lines.append(
            f"[{phase_name.get(u.phase_idx, u.phase_idx)}] {speaker}: {content}"
        )
    return "\n".join(lines)


async def _quote_actual(
    db: AsyncSession, session: SimulationSession, fb: dict
) -> None:
    """모델이 요약한 actual을 teacher_seq가 가리키는 교사 발화 원문으로 바꾼다.

    번호가 없거나 맞는 교사 발화가 없으면 모델 문자열을 그대로 둔다.
    phase_idx도 찾은 교사 발화의 장면으로 맞추고, 못 찾으면 장면 범위로 자른다 (#365).
    개별 지원은 1:1 교사 발화를 가리키는 항목만 남기고 나머지는 버린다 (#395).
    """
    names = {
        p.id: p.display_name
        for p in await session_service._personas(db, session.id)
    }
    teacher = {
        u.seq: u
        for u in await session_service._utterances(db, session.id)
        if u.speaker_type == "teacher"
    }
    last = len(await session_service._phases(db, session.id)) - 1
    for s in fb["utterance_suggestions"]:
        u = teacher.get(s.get("teacher_seq"))
        if u is None:
            s["phase_idx"] = min(max(s["phase_idx"], 0), max(last, 0))
            continue
        s["phase_idx"] = u.phase_idx
        to = names.get(u.target_persona_id)
        s["actual"] = f"({to}에게) {u.content}" if to else u.content

    # 개별 지원: 1:1 교사 발화를 가리키는 항목만 남기고 학생·장면·인용을 그 발화에서 채운다 (#395)
    kept = []
    for s in fb["individual_supports"]:
        u = teacher.get(s.get("teacher_seq"))
        if u is None or u.target_persona_id not in names:
            continue
        s["phase_idx"] = u.phase_idx
        s["persona"] = names[u.target_persona_id]
        s["actual"] = u.content
        kept.append(s)
    fb["individual_supports"] = kept


def _guideline_label(version: int | None) -> str:
    return f"커스텀 v{version}" if version else "기본값"


def render_markdown(
    envelope: dict,
    session: SimulationSession,
    phase_names: list[str] | None = None,
    picture_seqs: frozenset[int] = frozenset(),
) -> str:
    """모델이 쓴 글은 모두 strip_emojis를 거친다.

    picture_seqs: 제시 그림이 붙은 교사 발화의 seq. 항목의 teacher_seq가
    여기 있으면 인용 줄 끝에 PICTURE_MARK를 붙인다 (#510).
    """
    fb = envelope["feedback"]
    names = phase_names or []

    def clean(text) -> str:
        return strip_emojis(str(text)).strip()

    def line(text) -> str:
        # 한 줄 항목에 넣는 값: 줄바꿈이 절·목록 구조를 깨지 않게 접는다 (#395)
        return " ".join(clean(text).split())

    def mark(s: dict) -> str:
        return (
            f" {PICTURE_MARK}" if s.get("teacher_seq") in picture_seqs else ""
        )

    def phase_label(idx: int) -> str:
        return names[idx] if 0 <= idx < len(names) else f"장면 {idx + 1}"

    out = [
        TITLE,
        "",
        DISCLAIMER,
        "",
        f"- 세션: {session.id}",
        f"- 모델: {envelope['model_name']} · 응답 "
        f"{envelope['latency_ms'] / 1000:.1f}s · 적용 지침: "
        f"{_guideline_label(envelope.get('guideline_version'))}",
        f"- 생성 시각: {envelope['created_at']}",
        "",
        "## 위험 시나리오",
        "",
        SECTION_NOTE,
        "",
    ]
    for i, r in enumerate(fb["risk_scenarios"], 1):
        out += [
            f"### R{i}. {line(r['title'])}",
            "",
            clean(r["scene"]),
            "",
            f"- 근거 유형: {line(r['evidence_type'])}",
            "",
        ]

    out += ["## ① 교사 발화 추천", "", SECTION_NOTE, ""]
    for s in fb["utterance_suggestions"]:
        out += [
            f"### {line(phase_label(s['phase_idx']))}",
            "",
            f"- 실제 발화: {line(s['actual'])}{mark(s)}",
            f"- 추천 발화: {line(s['suggested'])}",
            f"- 의도: {line(s['intent'])}",
            "",
        ]

    out += ["## ② 진행 방향", "", SECTION_NOTE, ""]
    out += [f"- {line(d)}" for d in fb["progress_directions"]]
    out += ["", "## ③ 변경 방향", "", SECTION_NOTE, ""]
    out += [
        f"- **{line(c['kind'])}** {line(c['content'])}"
        for c in fb["change_directions"]
    ]
    out += ["", "## ④ 개별 지원", "", SECTION_NOTE, ""]
    supports = fb.get("individual_supports") or []
    for s in supports:
        out += [
            f"### {line(phase_label(s['phase_idx']))} · {line(s['persona'])}",
            "",
            f"- 1:1 발화: {line(s.get('actual', ''))}{mark(s)}",
            f"- 학생 반응 변화: {line(s['what_worked'])}",
            f"- 지도안 반영: {line(s['plan_suggestion'])}",
            "",
        ]
    if not supports:
        out.append(NO_SUPPORTS)
    return "\n".join(out) + "\n"


async def call_model(db: AsyncSession, session: SimulationSession, system: str):
    """피드백 1회 호출(저장 없음). 파싱 실패 → FEEDBACK_PARSE_FAILED."""
    user = await build_inputs(db, session)
    # 1:1 교사 발화가 있으면 ④를 비우지 못하는 스키마를 쓴다. 기준은 _quote_actual과 같다 (#406)
    names = {p.id for p in await session_service._personas(db, session.id)}
    utterances = await session_service._utterances(db, session.id)
    one_on_one = any(
        u.speaker_type == "teacher" and u.target_persona_id in names
        for u in utterances
    )
    call = {
        "kind": "feedback",
        "system": system,
        "user": user,
        "schema": FeedbackResultWithSupports if one_on_one else FeedbackResult,
    }
    images = []
    for u in [u for u in utterances if pictures.of(u)][-PICTURE_CAP:]:
        data = await asyncio.to_thread(pictures.read, session, u)
        if data is not None:
            images.append(
                (f"[제시 그림 #{u.seq}]", data, pictures.of(u)["mime"])
            )
    if images:
        call["images"] = images
    try:
        [result] = await gemini.call_many([call])
        retry = result.parsed is None and result.blocked and images
    except SimulationError as e:
        if e.code != "PICTURE_UNREADABLE":
            raise
        retry = True
    if retry:
        # 그림 때문에 막히거나 읽히지 않은 피드백은 그림 없이 한 번 더 부른다. 아니면 이 세션은 계속 실패다 (#508)
        call.pop("images")
        [result] = await gemini.call_many([call])
    if result.parsed is None:
        # minItems를 지키지 않는 모델이면 예전처럼 빈 ④로 받는다(502로 만들지 않는다)
        result = dataclasses.replace(
            result, parsed=gemini.parse_structured(FeedbackResult, result.text)
        )
    if result.parsed is None:
        raise SimulationError("FEEDBACK_PARSE_FAILED")
    return result


async def generate(db: AsyncSession, session: SimulationSession) -> dict:
    """envelope + cached. 미종료 → SESSION_NOT_FINISHED."""
    if session.status != "finished":
        raise SimulationError("SESSION_NOT_FINISHED")
    if session.feedback_json is not None:
        return {**session.feedback_json, "cached": True}

    guideline = await guidelines.current(db)
    # 지침이 꺼져 있으면 기본값(null)으로 기록한다
    version = guideline.version if guideline and guideline.enabled else None
    result = await call_model(
        db, session, await guidelines.system_prompt(db, guideline)
    )

    fb = result.parsed.model_dump()
    await _quote_actual(db, session, fb)
    envelope = {
        "feedback": fb,
        "model_name": result.model,
        "latency_ms": result.latency_ms,
        "guideline_version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    phases = await session_service._phases(db, session.id)
    md = render_markdown(envelope, session, [p.name for p in phases])
    saved = ReportStorageService(base_dir=REPORTS_DIR).save_report(
        session.user_id, f"simulation_{session.id}.md", md
    )
    # 동시 생성: 먼저 저장한 쪽만 남기고 이쪽 파일은 지운다
    written = await db.execute(
        update(SimulationSession)
        .where(
            SimulationSession.id == session.id,
            SimulationSession.feedback_json.is_(None),
        )
        .values(
            feedback_json=envelope,
            feedback_guideline_version=version,
            feedback_report_path=saved["file_path"],
        )
    )
    await db.commit()
    if written.rowcount == 0:
        Path(saved["file_path"]).unlink(missing_ok=True)
        await db.refresh(session)
        return {**session.feedback_json, "cached": True}
    return {**envelope, "cached": False}
