"""
시뮬레이션 세션: 생성, 장면 진입, 말하기, 전이, 종료, 상태 조회 (PLAN 2.6)

Gemini 호출이 모두 끝난 뒤에만 DB에 쓴다(실패 시 아무것도 남기지 않음).
"""

import asyncio
import json
import random
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.simulation_persona import SimulationPersona
from app.models.simulation_phase import SimulationPhase
from app.models.simulation_session import SimulationSession
from app.models.simulation_utterance import SimulationUtterance
from app.schemas.simulation import CreateSessionRequest, Persona, SayRequest
from app.services.prompt_loader_service import PromptLoaderService
from app.services.simulation import (
    gemini,
    lessonplan_source,
    library,
    persona_pool,
    pictures,
)
from app.services.simulation.adaptation import adapt_many
from app.services.simulation.agreement import compute_agreement
from app.services.simulation.errors import SimulationError
from app.services.simulation.llm_schemas import (
    STUCK_SUMMARY,
    StudentReaction,
    stuck_only,
)
from app.utils.timestamps import utc_iso

PHASE_FIELDS = (
    "name",
    "minutes",
    "teacher_prompt",
    "task",
    "materials",
    "cautions",
    "source_span",
)


async def get_owned_session(
    db: AsyncSession, sid: int, user_id: int
) -> SimulationSession:
    """없거나 남의 세션 → SESSION_NOT_FOUND (403이 아니라 404)."""
    session = await db.scalar(
        select(SimulationSession).where(
            SimulationSession.id == sid,
            SimulationSession.user_id == user_id,
        )
    )
    if session is None:
        raise SimulationError("SESSION_NOT_FOUND")
    return session


async def create_session(
    db: AsyncSession, user_id: int, body: CreateSessionRequest
) -> SimulationSession:
    upload = await lessonplan_source.get_latest_upload(db, user_id)
    if upload is None:
        raise SimulationError("NO_UPLOAD")
    limit = await persona_pool.effective_max_personas(db)
    requested = (
        len(body.personas) if body.personas is not None else body.random.n
    )
    if requested > limit:
        raise SimulationError("TOO_MANY_PERSONAS")

    # 페르소나 결정: custom:<id>는 라이브러리 번안본을 복사, 데이터셋만 번안
    custom = {}
    if body.personas is not None:
        refs = [p.ref for p in body.personas]
        names = [p.pseudonym for p in body.personas]
        if len(set(names)) != len(names) or any(
            n not in persona_pool.NAME_POOL for n in names
        ):
            raise SimulationError("DUPLICATE_PSEUDONYM")
        custom_refs = [r for r in refs if r.startswith("custom:")]
        ids = [r.removeprefix("custom:") for r in custom_refs]
        # "custom:01"처럼 같은 항목을 다른 철자로 두 번 앉히지 못하게 한다
        if not all(i.isdecimal() and str(int(i)) == i for i in ids):
            raise SimulationError("UNKNOWN_PERSONA")
        items = await library.snapshot_for_session(
            db, user_id, [int(i) for i in ids]
        )
        custom = dict(zip(custom_refs, items))
        dataset_refs = [r for r in refs if r not in custom]
        by_ref = dict(
            zip(dataset_refs, persona_pool.resolve_refs(dataset_refs))
        )
    else:
        pick = body.random
        seed = pick.seed if pick.seed is not None else random.randrange(2**31)
        raws = persona_pool.sample(
            persona_pool.load_pool(), pick.grade, pick.level, pick.n, seed
        )
        names = persona_pool.assign_pseudonyms(
            [r["gender"] for r in raws], seed
        )
        refs = [str(r["id"]) for r in raws]
        by_ref = dict(zip(refs, raws))
    adapted_by_ref = dict(zip(by_ref, await adapt_many(list(by_ref.items()))))
    seats, adapted = [], []
    for ref in refs:
        if ref in custom:
            item = custom[ref]
            seats.append(
                {
                    "source": "custom",
                    "source_record_id": item.id,
                    "raw_profile": item.raw_profile,
                }
            )
            adapted.append((item.adapted_profile, item.adapted_level))
        else:
            seats.append(
                {
                    "source": "dataset",
                    "source_record_id": by_ref[ref]["id"],
                    "raw_profile": by_ref[ref],
                }
            )
            adapted.append(adapted_by_ref[ref])

    session = SimulationSession(
        user_id=user_id,
        upload_id=upload.id,
        status="running",
        current_phase_idx=0,
        persona_count=len(seats),
        model_name=settings.GEMINI_SIM_MODEL,
    )
    db.add(session)
    await db.flush()
    for idx, phase in enumerate(body.phases):
        db.add(
            SimulationPhase(
                session_id=session.id, idx=idx, **phase.model_dump()
            )
        )
    for seat_idx, (seat, name, (profile, level)) in enumerate(
        zip(seats, names, adapted)
    ):
        db.add(
            SimulationPersona(
                session_id=session.id,
                seat_idx=seat_idx,
                display_name=name,
                color_key=f"p{seat_idx + 1}",
                adapted_profile=profile,
                adapted_level=level,
                **seat,
            )
        )
    await db.commit()
    await db.refresh(session)
    return session


async def _phases(db, sid):
    return list(
        await db.scalars(
            select(SimulationPhase)
            .where(SimulationPhase.session_id == sid)
            .order_by(SimulationPhase.idx)
        )
    )


async def _personas(db, sid):
    return list(
        await db.scalars(
            select(SimulationPersona)
            .where(SimulationPersona.session_id == sid)
            .order_by(SimulationPersona.seat_idx)
        )
    )


async def _utterances(db, sid, phase_idx=None):
    query = select(SimulationUtterance).where(
        SimulationUtterance.session_id == sid
    )
    if phase_idx is not None:
        query = query.where(SimulationUtterance.phase_idx == phase_idx)
    return list(await db.scalars(query.order_by(SimulationUtterance.seq)))


def _utterance_out(u: SimulationUtterance) -> dict:
    return {
        "id": u.id,
        "seq": u.seq,
        "phase_idx": u.phase_idx,
        "speaker_type": u.speaker_type,
        "persona_id": u.persona_id,
        "target_persona_id": u.target_persona_id,
        "content": u.content,
        "structured": u.structured,
        "failed": u.speaker_type == "student" and u.structured is None,
        "model_name": u.model_name,
        "latency_ms": u.latency_ms,
        "created_at": utc_iso(u.created_at),
        "picture_url": (
            f"/api/simulation/sessions/{u.session_id}/utterances/{u.id}/picture"
            if pictures.of(u)
            else None
        ),
    }


async def _teacher_turns_used(db, sid) -> int:
    teacher = await db.scalars(
        select(SimulationUtterance.structured).where(
            SimulationUtterance.session_id == sid,
            SimulationUtterance.speaker_type == "teacher",
        )
    )
    return sum(1 for s in teacher if (s or {}).get("source") == "user")


async def _agreement(db, sid) -> dict:
    """현재 장면의 동의 상태."""
    idx = (await db.get(SimulationSession, sid)).current_phase_idx
    return compute_agreement(
        idx, await _personas(db, sid), await _utterances(db, sid, idx)
    )


async def _turn_result(db, sid, utterances) -> dict:
    return {
        "utterances": [_utterance_out(u) for u in utterances],
        "failed_persona_ids": [
            u.persona_id
            for u in utterances
            if u.speaker_type == "student" and u.structured is None
        ],
        "agreement": await _agreement(db, sid),
        "teacher_turns_used": await _teacher_turns_used(db, sid),
    }


def _last_valid(utterances, persona_id) -> dict:
    """그 학생의 이번 장면 마지막 유효 반응의 structured. 없으면 {}."""
    for u in reversed(utterances):
        if (
            u.speaker_type == "student"
            and u.persona_id == persona_id
            and u.structured is not None
        ):
            return u.structured
    return {}


def _previous_understanding(utterances, persona_id) -> int | None:
    """그 학생의 이번 장면 마지막 유효 반응의 이해도. 없으면 None."""
    return _last_valid(utterances, persona_id).get("understanding")


def _previous_artifact(utterances, persona_id) -> str:
    return _last_valid(utterances, persona_id).get("artifact") or ""


def _shown_before(persona_id, idx, history) -> dict[int, str]:
    """이 학생의 이전 장면별 마지막 비어 있지 않은 산출물, 없으면 마지막 발화.

    파싱 실패 행(structured=None)의 content는 모델 원문이라 쓰지 않는다.
    """
    shown, with_artifact = {}, set()
    for u in history:
        if not (
            u.phase_idx < idx
            and u.speaker_type == "student"
            and u.persona_id == persona_id
            and u.structured is not None
        ):
            continue
        if artifact := (u.structured.get("artifact") or "").strip():
            shown[u.phase_idx] = artifact
            with_artifact.add(u.phase_idx)
        elif u.phase_idx not in with_artifact:
            shown[u.phase_idx] = u.content
    return shown


# 후속 턴 안내: 대화록에 쌓인 자기 '모르겠어요'를 되풀이하지 않게 마지막 교사 줄 바로 뒤에 둔다.
# 시스템 프롬프트 규칙과 자기 줄 표기는 효과가 없었다 (#353)
TURN_NOTE = (
    "[이번 반응] 바로 위 교사 발화에 대한 이 학생의 반응 1개를 만듭니다. "
    "교사가 이 학생이 겪은 일, 지금 눈앞에 보이는 것, 예/아니오로 답할 수 있는 것, "
    "교사가 방금 알려 준 것을 물었으면, 이 학생은 '모르겠어요'로 넘기지 않고 "
    "프로필의 말투대로 짧게 그 물음에 답합니다. "
    "눈앞의 것을 보고 크기나 차이를 어림해 보라고 했을 때도 짧게 어림해서 답합니다. "
    "까닭, 원리, 방법, 용어를 물었으면 교사가 가르쳐 주기 전에는 프로필대로 모르는 상태를 유지합니다. "
    "이 학생이 앞에서 한 말을 그대로 되풀이하지 않습니다."
)


def student_call(
    persona: SimulationPersona,
    phase,
    transcript: list[str],
    previous: int | None = None,
    *,
    phases,
    history,
    images=(),
):
    """학생 반응 1건의 call_structured 인자.

    transcript = 이번 장면 대화 줄, phases = 전체 장면, history = 세션 전체 발화,
    images = 이 학생에게 붙일 제시 그림 (#508).
    """
    profile = {
        "가명": persona.display_name,
        "학년": persona.raw_profile.get("grade"),
        **(
            {"성별": persona_pool.GENDER_LABEL[gender]}
            if (gender := persona.raw_profile.get("gender"))
            in persona_pool.GENDER_LABEL
            else {}
        ),
        "학업 수준": persona.adapted_level,
        **persona.adapted_profile,
    }
    system = (
        PromptLoaderService().get_prompt("sim_student")
        + "\n\n[나의 프로필]\n"
        + json.dumps(profile, ensure_ascii=False)
    )
    user = "\n".join(
        [
            f"[현재 장면] {phase.name}"
            + (f" ({phase.minutes}분)" if phase.minutes else ""),
            f"과업: {phase.task or '(없음)'}",
            f"자료: {phase.materials or '(없음)'}",
            "",
            "[수업 흐름]",
            *(
                f"{p.idx + 1}. {p.name} — {p.task or '(없음)'}"
                + (
                    f" / 교사 발문: {p.teacher_prompt}"
                    if p.teacher_prompt
                    else ""
                )
                + (" (지금)" if p.idx == phase.idx else "")
                for p in phases
            ),
            *(
                [
                    "[이전 장면에서 내가 보인 것]",
                    *(
                        f"{i + 1}. {phases[i].name}: {line}"
                        for i, line in shown.items()
                    ),
                ]
                if (shown := _shown_before(persona.id, phase.idx, history))
                else []
            ),
            *([f"[직전 이해도] {previous}"] if previous is not None else []),
            "[이번 장면 대화]",
            *transcript,
            *([TURN_NOTE] if previous is not None else []),
        ]
    )
    return {
        "kind": "student",
        "system": system,
        "user": user,
        "schema": StudentReaction,
        "persona_key": (
            f"custom:{persona.source_record_id}"
            if persona.source == "custom"
            else str(persona.source_record_id)
        ),
        # 그림 없는 호출은 인자가 지금과 같다 (#508)
        **({"images": list(images)} if images else {}),
    }


# 한 반응당 이해도 상승 상한 (#310, prompt sim_student 규칙)
UNDERSTANDING_MAX_RISE = 20

# 따라 하기·같은 산출물 다시 말하기 판정 길이 (#319, 실세션 8–10 재생으로 정함)
ECHO_MIN_CORE = 10
# 따옴표로 알려 준 답과 겹친 부분 밖 나머지("보는 거요"·바뀐 어미) 길이 상한
# (#332 꼬리, #337 공통 부분, 실세션 8–13: 대상 3자·비대상 8자)
ECHO_MAX_TAIL = 5
SAME_ARTIFACT_MAX_CORE = 10
# 따옴표 밖 교사 말 따라 하기 (#366): 3자 이상 공통 조각의 합이 core의 60% 이상
# ponytail: 실세션 #20 3건(비율 0.64–0.76)과 가장 가까운 정상 반응(0.52)에 맞춘 값. 절 순서를
# 바꾸거나 낱말을 대부분 바꾼 따라 하기는 못 잡는다. 사례가 더 쌓이면 다시 본다
UNQUOTED_ECHO_MIN_PIECE = 3
UNQUOTED_ECHO_RATIO = 0.6
# 군말을 뗀 core가 이것뿐이면 맞장구다 ("네, 알겠어요, 선생님." → "알겠어요선생님",
# "네, 맞아요." → "맞아", "네맞아요" → "네맞아"처럼 맞아·맞습니다 형태도 닫힌 목록으로 받는다, #393)
_ACK = re.compile(
    r"(?:네)?(?:알겠(?:어요?|습니다)?|맞아요?|맞습니다)?(?:선생님|쌤)?"
)
# '모르겠어요'뿐인 반응의 core. 낱말 규칙은 매번 샜으므로 재생에서 본 형태의 닫힌 목록만 쓴다 (#353, #357)
_STUCK_ONLY_CORES = frozenset(
    {
        "모르겠어",
        "잘모르겠어",
        "몰라",
        "잘몰라",
        "잘잘몰라",
        "그게잘모르겠어",
        "글쎄요잘모르겠어",
        "그냥잘모르겠어",
        "너무어려워서잘모르겠어",
        "모르겠어요너무어려워",
        "갑자기어려운말이나와서잘모르겠어",
        "갑자기너무어려워져서잘모르겠어",
        "무슨말씀이신지잘모르겠어",
        "저기요무슨말씀이신지잘모르겠어",
        "글쎄요정확히는잘모르겠어",
        "잘잘모르겠어",
        "혼자서는잘모르겠어",
        "어떻게하는지잘모르겠어",
        "어떻게해야되는지잘모르겠어",
    }
)
# 다짐뿐인 반응의 core 짜임 (#358, #361, #384). core 전체가 맞아야 하므로 목적어·과업 내용이
# 붙은 할 일 약속('자로재어볼게')은 빠진다. 앞에 '모르겠어요'뿐 형태(+그냥)가 와도 다짐이다.
# '열심히' 같은 가운데 말 없이 '해볼게'만 한 말은 다짐이 아니다. 시간·범위 앞말, '약속이요',
# 조건절('같이해주시면')은 교사 말을 받아 온 닫힌 목록이다 (#384)
# '다음 차시에도'를 받은 '차시'와 명사를 뺀 '다음에도'도 같은 목록에 든다 (#425)
# 끝말 '참여해보겠습니다'는 E2E 저장 반응에서, '참여해볼게'는 트리아지 실호출에서 나온 형태다 (#432)
_PLEDGE = re.compile(
    rf"(?:(?:{'|'.join(sorted(_STUCK_ONLY_CORES))})요?)?(?:그냥)?(?:약속이요)?"
    r"(?:(?:선생님이)?(?:같이해주시면|도와주시면))?(?:선생님|쌤)?"
    r"(?:저도|저|(?:다음|이번|오늘|남은)(?:활동|시간|수업|차시)(?:도|에는|에도|동안|까지)"
    r"|다음에도|오늘도|마지막까지|끝까지|앞으로|이제|더|꼭|조금만더|차근차근|이어서)*"
    r"(?:(?:열심히|최선을다해|노력해서|잘|힘내서|포기하지않고|끝까지)"
    r"(?:해볼게|할게|하겠습니다|해보겠습니다|배울게|참여할게|참여하겠습니다"
    r"|참여해보겠습니다|참여해볼게)"
    r"|노력(?:할게|해볼게|하겠습니다)|최선을다(?:할게|하겠습니다))"
)
# _core는 소수점을 떼므로 "1.2요"→"12요" 같은 수치 고침은 숫자로 가린다
# 숫자와 숫자에 맞닿은(공백만 사이에 둔) 부호·연산 기호. 부호·연산만 고친 답도 다른 수치다 (#393)
_NUMBER = re.compile(
    r"\d+(?:\.\d+)?|(?<=\d)\s*[-+−×÷*/=<>]|[-+−×÷*/=<>](?=\s*\d)"
)
# 숫자 사이 천 단위 쉼표는 같은 값이다 ("1,000" = "1000")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# 같은 부호·연산의 다른 표기는 같은 기호다 ("−5" = "-5", "3×2" = "3*2")
_SAME_SYMBOL = str.maketrans("−×÷", "-*/")
_FILLER = re.compile(
    r"^(?:[\s,.…!?~]*(?:어+|저기|저|음+|네|아+|응)(?=[\s,.…!?~]|$))+"
)
_SEPARATORS = re.compile(r"[\s\W_]+")
# 같은 따옴표 쌍만 구간으로 본다. ASCII 따옴표는 영문·숫자 뒤(It's)면 여는 따옴표가 아니다.
# 모양별로 따로 찾아 다른 모양 안에 든 구간도 잡는다
# ponytail: ASCII 홑따옴표 구간 안의 아포스트로피('It's …')는 구간을 끝낸다. 교사가 영어 문장을 인용하면 고친다
_QUOTED = [
    re.compile(p)
    for p in (
        r"(?<![A-Za-z0-9])'([^']+)'",
        r"(?<![A-Za-z0-9])\"([^\"]+)\"",
        r"‘([^’]+)’",
        r"“([^”]+)”",
    )
]


def _plain(text: str) -> str:
    return _SEPARATORS.sub("", text)


def _numbers(utterance: str) -> list[str]:
    return [
        t.strip().translate(_SAME_SYMBOL)
        for t in _NUMBER.findall(_THOUSANDS.sub("", utterance))
    ]


def _core(utterance: str) -> str:
    """앞쪽 군말, 공백·문장부호, 끝 '요' 하나를 뺀 발화 핵심."""
    core = _plain(_FILLER.sub("", utterance))
    return core[:-1] if core.endswith("요") else core


def _quoted_echo(core: str, teacher: str) -> bool:
    """교사가 따옴표로 준 문구를 거의 그대로 따라 한 발화인지 (#332, #337).

    따옴표 구간과의 가장 긴 공통 부분이 ECHO_MIN_CORE자 이상이고 그 밖의 나머지가
    ECHO_MAX_TAIL자 이하면 따라 하기다. 앞 절을 빼거나 어미만 바꾼 경우(#337)도
    잡는다. 구간 전체를 담은 경우(#332)는 공통 부분이 구간 전체인 특수한 경우다.
    """
    for quoted in _QUOTED:
        for span in map(_core, quoted.findall(teacher)):
            if len(span) < ECHO_MIN_CORE:
                continue
            common = (
                SequenceMatcher(None, core, span, autojunk=False)
                .find_longest_match(0, len(core), 0, len(span))
                .size
            )
            if common >= ECHO_MIN_CORE and len(core) - common <= ECHO_MAX_TAIL:
                return True
    return False


def _unquoted_echo(core: str, teacher: str) -> bool:
    """따옴표 밖 교사 말을 몇 마디 빼거나 더하고 어미만 바꿔 따라 한 발화인지 (#366).

    따옴표 구간은 _quoted_echo가 따로 본다. 학습 목표를 다시 말하라는 과제처럼
    따옴표 안 문구를 다시 쓰는 반응을 여기서 잡지 않으려고 구간을 지운다.
    """
    for quoted in _QUOTED:
        teacher = quoted.sub(" ", teacher)
    blocks = SequenceMatcher(
        None, core, _plain(teacher), autojunk=False
    ).get_matching_blocks()
    sizes = [b.size for b in blocks]
    covered = sum(s for s in sizes if s >= UNQUOTED_ECHO_MIN_PIECE)
    return (
        len(core) >= ECHO_MIN_CORE
        and max(sizes) >= ECHO_MIN_CORE
        and covered / len(core) >= UNQUOTED_ECHO_RATIO
    )


# 빈 확인: 짧은 앞말(칭찬·호명) + '알겠지?/이해됐어?'뿐인 교사 말. 닫힌 목록 (#410)
_EMPTY_CHECK = re.compile(
    r"(?:이제|인제|여기까지)?(?:는)?(?:좀|다|잘|완전히|확실히)?"
    r"(?:알겠(?:지|니|죠|어|나요)"
    r"|이해가?(?:했|됐|되었)(?:지|니|죠|어|나요)"
    r"|이해가?(?:되|돼)(?:지|니|죠|나요)?)요?"
)


def _empty_check(teacher: str) -> bool:
    parts = [p for p in map(_plain, re.split(r"[,.!?…~]+", teacher)) if p]
    return (
        bool(parts)
        and bool(_EMPTY_CHECK.fullmatch(parts[-1]))
        and len("".join(parts[:-1])) < ECHO_MIN_CORE
    )


# 보고뿐인 발화에서 교사 말 밖의 낱말로 받아 주는 닫힌 목록 (#413)
_REPORT_WORD = re.compile(
    r"네|예|저도|저는|저|제가|선생님|쌤|다|모두|전부|잘|방금|이제|벌써|이미|지금|일단"
    r"|다음|활동(?:으로|도|을)?|준비(?:가|도|는)?|넘어가도|넘어가면|될|것|같아요|좋아요|돼요|됩니다"
    r"|(?:준비)?(?:다)?(?:했|됐|되었|끝났|끝냈|마쳤|완료했|저장했|제출했|등록했|눌렀|올렸|적었|썼|남겼)"
    r"(?:어요?|습니다)"
)
_PAST_ENDING = re.compile(r"(?:어요|어|습니다)$")


def _done_word(word: str) -> bool:
    """받침 ㅆ + '어요/어/습니다'로 끝나는 낱말. '있-'·'겠-'은 과거가 아니다."""
    m = _PAST_ENDING.search(word)
    if not m or m.start() == 0:
        return False
    c = word[m.start() - 1]
    return (
        "가" <= c <= "힣" and (ord(c) - 0xAC00) % 28 == 20 and c not in "있겠"
    )


# 보고에 올 수 있는 문장부호. 글자·공백·이 넷 밖의 문자가 하나라도 있으면 수나 기호가 든 말이다.
# 물결표는 낱말 사이에서 범위('A~C')를 뜻할 수 있어 넣지 않는다 (#413)
_REPORT_MARKS = frozenset(",.!…")


def _has_number_or_symbol(text: str) -> bool:
    """글자(isalpha)·공백·문장부호 네 가지가 아닌 문자가 있는지 (#413)."""
    return any(
        not (c.isalpha() or c.isspace() or c in _REPORT_MARKS) for c in text
    )


def _report_only(utterance: str, teacher: str) -> bool:
    """교사 말에 나온 낱말과 닫힌 목록만으로 '했다/됐다'고 한 발화인지 (#413)."""
    if re.search(r"[?？]", utterance):
        return False
    for quoted in _QUOTED:  # #366처럼 따옴표 구간은 뺀다
        teacher = quoted.sub(" ", teacher)
    plain = _plain(teacher)
    words = re.findall(r"[^\W_]+", utterance)
    return (
        any(_done_word(w) for w in words)
        and not any(w in ("안", "아직") or w.startswith("못") for w in words)
        and all(_REPORT_WORD.fullmatch(w) or w[:2] in plain for w in words)
        # 앞 두 글자 비교는 수·식을 못 가리므로 수나 기호가 든 말은 보고로 보지 않는다 (#413)
        and not _has_number_or_symbol(utterance)
    )


def student_utterance(
    session_id: int,
    phase_idx: int,
    seq: int,
    persona: SimulationPersona,
    result: gemini.LLMResult,
    first: bool = False,
    previous: int | None = None,
    *,
    teacher: str = "",
    previous_artifact: str = "",
    previous_utterance: str = "",
) -> SimulationUtterance:
    """파싱 실패면 structured=NULL, content=모델 원문."""
    reaction = result.parsed
    structured = reaction.model_dump() if reaction else None
    if (
        structured
        and structured["misconception"]
        and (same := structured["artifact"].strip())
        and same == previous_artifact.strip()
        and stuck_only(structured["utterance"], "")
    ):
        # 직전 산출물을 그대로 들고 온 질문·막힘 반응엔 새로 보인 생각이 없다 (#341)
        structured["misconception"] = ""
    if (
        structured
        and not structured["on_task"]
        and previous is not None
        and not structured["misconception"]
    ):
        # 곁가지·진행 지시 반응은 직전 값 유지 규칙을 모델이 어긴다 (#306)
        structured["understanding"] = previous
    if structured and previous is not None:
        core = _core(structured["utterance"])
        artifact = structured["artifact"].strip()
        if (
            (len(core) >= ECHO_MIN_CORE and core in _plain(teacher))
            or _quoted_echo(core, teacher)
            or (
                _unquoted_echo(core, teacher)
                and (not artifact or artifact == previous_artifact.strip())
            )
            or (
                artifact
                and artifact == previous_artifact.strip()
                and len(core) <= SAME_ARTIFACT_MAX_CORE
            )
            or (
                len(core) >= ECHO_MIN_CORE
                and core in _core(previous_utterance)
                and (not artifact or artifact == previous_artifact.strip())
            )
            or (
                _report_only(structured["utterance"], teacher)
                and (not artifact or artifact == previous_artifact.strip())
            )
        ):
            # 교사 말 따라 하기(따옴표 답 + 짧은 꼬리, 새 산출물 없는 따옴표 밖 설명 되풀이 포함)·
            # 같은 산출물 짧게 다시 말하기·새 산출물 없이 자기 직전 말(또는 그 일부) 되풀이·
            # 새 산출물 없이 교사 말 낱말로 했다·됐다고만 한 보고는
            # 새로 보인 이해가 없는데 모델이 이해도를 올린다 (#319, #332, #336, #366, #413)
            structured["understanding"] = min(
                structured["understanding"], previous
            )
        if (
            # 말로 한 맞장구와 자기 직전 말 그대로는 새 산출물이 붙어도 올리지 않는다 (#393)
            (
                _ACK.fullmatch(core)
                and re.search(r"[^\W_]", structured["utterance"])
            )
            or (
                core
                and core == _core(previous_utterance)
                and _numbers(structured["utterance"])
                == _numbers(previous_utterance)
            )
            or (
                (not artifact or artifact == previous_artifact.strip())
                and (not core or core in _STUCK_ONLY_CORES)
            )
            or _empty_check(teacher)
        ):
            # 말로 한 맞장구·자기 직전 말 그대로·빈 확인 뒤 반응은 산출물과 무관하게, 침묵·'모르겠어요'뿐인
            # 반응은 새 산출물이 없을 때 새로 보인 이해가 없는데 모델이 이해도를 올린다 (#352, #353, #393, #410).
            structured["understanding"] = min(
                structured["understanding"], previous
            )
        if (
            _PLEDGE.fullmatch(core)
            and not re.search(r"[?？]", structured["utterance"])
            # 따옴표가 든 말은 교사가 준 예문을 옮긴 것일 수 있어 다짐으로 치지 않는다 (#425)
            and not re.search(r"[\"'“”‘’「」『』]", structured["utterance"])
            and (not artifact or artifact == previous_artifact.strip())
            and not structured["misconception"]
            # #330·#341이 비운 실제 오개념도 본다. 막힘 요약만 비운 경우는 다짐이다
            and not (
                reaction._raw_misconception.strip()
                and not STUCK_SUMMARY.search(
                    reaction._raw_misconception.strip()
                )
            )
        ):
            # 물음표 없는 다짐뿐인 후속 반응은 이해도를 올리지 않고 장면 동의로만 친다 (#358, #361, #384)
            structured["understanding"] = min(
                structured["understanding"], previous
            )
            structured["pledge"] = True
    if structured and previous is not None:
        # 상승폭 규칙 "한 번에 20 넘게 오르지 않는다"를 모델이 어긴다 (#310)
        structured["understanding"] = min(
            structured["understanding"], previous + UNDERSTANDING_MAX_RISE
        )
    if first and structured:
        # 장면 첫 반응은 산출물과 무관하게 80 미만 (#318, #302)
        structured["understanding"] = min(structured["understanding"], 79)
    return SimulationUtterance(
        session_id=session_id,
        phase_idx=phase_idx,
        seq=seq,
        speaker_type="student",
        persona_id=persona.id,
        content=(
            (reaction.utterance or f"({reaction.action})")
            if reaction
            else result.text
        ),
        structured=structured,
        model_name=result.model,
        temperature=result.temperature,
        latency_ms=result.latency_ms,
    )


async def next_seq(db, sid) -> int:
    current = await db.scalar(
        select(func.max(SimulationUtterance.seq)).where(
            SimulationUtterance.session_id == sid
        )
    )
    return (current or 0) + 1


async def enter_phase(
    db: AsyncSession, session: SimulationSession, idx: int
) -> dict:
    """phase_enter → 교사(지도안 발문) → 학생 반응(좌석 순).

    이미 들어온 장면이면 저장본을 돌려준다.
    """
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    if idx != session.current_phase_idx:
        raise SimulationError("PHASE_NOT_CURRENT")
    stored = await _utterances(db, session.id, idx)
    if stored:
        return await _turn_result(db, session.id, stored)

    phases = await _phases(db, session.id)
    phase = phases[idx]
    personas = await _personas(db, session.id)
    transcript = [f"교사(전체): {phase.teacher_prompt}"]
    history = await _utterances(db, session.id)
    results = await gemini.call_many(
        [
            student_call(p, phase, transcript, phases=phases, history=history)
            for p in personas
        ]
    )
    await _lock_running(db, session, idx, moved="PHASE_NOT_CURRENT")
    stored = await _utterances(db, session.id, idx)
    if stored:
        result = await _turn_result(db, session.id, stored)
        await db.rollback()  # 잠금만 풀고 아무것도 쓰지 않는다
        return result

    seq = await next_seq(db, session.id)
    rows = [
        SimulationUtterance(
            session_id=session.id,
            phase_idx=idx,
            seq=seq,
            speaker_type="system",
            content=f"{phase.name} 장면 시작",
            structured={"type": "phase_enter"},
        ),
        SimulationUtterance(
            session_id=session.id,
            phase_idx=idx,
            seq=seq + 1,
            speaker_type="teacher",
            content=phase.teacher_prompt,
            structured={"source": "plan"},
        ),
    ]
    rows += [
        student_utterance(session.id, idx, seq + 2 + i, p, r, first=True)
        for i, (p, r) in enumerate(zip(personas, results))
    ]
    db.add_all(rows)
    try:
        await db.commit()
    except IntegrityError:
        # 동시 진입: 먼저 쓴 쪽의 저장본을 돌려준다
        await db.rollback()
    stored = await _utterances(db, session.id, idx)
    return await _turn_result(db, session.id, stored)


async def load_state(db: AsyncSession, session: SimulationSession) -> dict:
    sid = session.id
    latest = await lessonplan_source.get_latest_upload(db, session.user_id)
    upload = await db.get(LessonPlanUpload, session.upload_id)
    return {
        "session": {
            "id": sid,
            "status": session.status,
            "current_phase_idx": session.current_phase_idx,
            "persona_count": session.persona_count,
            "model_name": session.model_name,
            "upload_id": session.upload_id,
            "lessonplan_filename": upload.original_filename or upload.filename,
            "created_at": utc_iso(session.created_at),
            "finished_at": utc_iso(session.finished_at),
            "teacher_turns_used": await _teacher_turns_used(db, sid),
            "has_feedback": session.feedback_json is not None,
            "is_latest_upload": latest is not None
            and latest.id == session.upload_id,
        },
        "phases": [
            {"idx": p.idx, **{f: getattr(p, f) for f in PHASE_FIELDS}}
            for p in await _phases(db, sid)
        ],
        "personas": [
            {f: getattr(p, f) for f in Persona.model_fields}
            for p in await _personas(db, sid)
        ],
        "utterances": [_utterance_out(u) for u in await _utterances(db, sid)],
        "agreement": await _agreement(db, sid),
    }


def _transcript_line(u: SimulationUtterance, names: dict) -> str:
    if u.speaker_type == "teacher":
        to = names.get(u.target_persona_id)
        return f"교사({to + '에게' if to else '전체'}): {u.content}"
    # 오개념 태그를 보이면 학생 모델이 남의·이전 오개념을 옮겨 적는다 (#274)
    # 산출물 태그도 주인 이름이 없으면 다른 학생이 옮겨 적는다 (#348)
    name = names[u.persona_id]
    return f"{name}: {student_evidence(u, misconception=False, owner=name)}"


# 학생 호출 하나에 붙이는 제시 그림 수: 그 국면에서 볼 수 있는 최근 것만 (#508)
PICTURE_CAP = 3
PICTURE_NOTICE = "제시 그림 때문에 반응을 만들지 못했을 수 있습니다."
# 그 학생 호출에 붙지 않는 그림 줄의 표시 (#516)
PICTURE_ELSEWHERE = "(다른 학생에게만 보여 준 그림)"
PICTURE_UNSEEN = "(지금은 볼 수 없는 그림)"


async def _student_views(session, utterances, names, personas, fresh=None):
    """학생별 ({id: 대화 줄}, {id: 첨부}). 그림 줄의 표시와 첨부를 여기 한 곳에서 정한다 (#516).

    첨부: 전체 발화와 그 학생에게 한 1:1 발화의 그림 중 최근 PICTURE_CAP장 (#508).
    붙는 그림의 줄 끝에만 (제시 그림 N)을 달고, 나머지 그림 줄에는 번호 없는 표시를 단다.
    번호는 장면 안 그림 순서라 학생마다 같다.
    fresh = {id(발화): 바이트}, 아직 저장하지 않은 이번 발화의 그림 (#508).
    """
    # pictured = [(번호, 그림 붙은 교사 발화, 줄 위치)]
    lines, pictured = [], []
    for u in utterances:
        if u.speaker_type == "system":
            continue
        if pictures.of(u):
            pictured.append((len(pictured) + 1, u, len(lines)))
        lines.append(_transcript_line(u, names))
    transcripts, images, cache = {}, {}, dict(fresh or {})
    for p in personas:
        transcripts[p.id], images[p.id] = list(lines), []
        mine = [
            n for n, u, _ in pictured if u.target_persona_id in (None, p.id)
        ]
        for n, u, at in pictured:
            mark = PICTURE_UNSEEN if n in mine else PICTURE_ELSEWHERE
            if n in mine[-PICTURE_CAP:]:
                if id(u) not in cache:
                    cache[id(u)] = await asyncio.to_thread(
                        pictures.read, session, u
                    )
                if cache[id(u)] is not None:
                    images[p.id].append(
                        (
                            f"[제시 그림 {n}]",
                            cache[id(u)],
                            pictures.of(u)["mime"],
                        )
                    )
                    mark = f"(제시 그림 {n})"
            transcripts[p.id][at] += f" {mark}"
    return transcripts, images


def _picture_notice(personas, results, images) -> str | None:
    """그림을 붙인 호출이 차단되어 실패한 반응이 있으면 안내 (#508)."""
    hit = any(
        r.blocked and r.parsed is None and images[p.id]
        for p, r in zip(personas, results)
    )
    return PICTURE_NOTICE if hit else None


def student_evidence(
    u: SimulationUtterance, misconception: bool = True, owner: str = ""
) -> str:
    """모델용 대화록: 발화 + 비어 있지 않은 산출물·오개념. 실패 반응은 원문."""
    s = u.structured or {}
    fields = [("artifact", f"{owner}의 산출물" if owner else "산출물")]
    if misconception:
        fields.append(("misconception", "오개념"))
    tags = [f"[{label}: {s[key]}]" for key, label in fields if s.get(key)]
    return " ".join([u.content, *tags])


async def _commit_or_conflict(db) -> None:
    """seq 유니크 충돌 = 동시 요청 → 아무것도 남기지 않고 CONFLICT_RETRY."""
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise SimulationError("CONFLICT_RETRY")


async def _lock_running(
    db, session: SimulationSession, idx: int, moved="CONFLICT_RETRY"
) -> None:
    """쓰기 잠금을 잡은 채 진행 중·같은 장면인지 확인한다.

    잠금은 이 요청의 커밋·롤백까지 유지되므로 그 사이 다른 요청의 종료·전이·
    발화가 끼어들 수 없다. 이미 바뀌었으면 아무것도 쓰지 않는다.
    """
    locked = await db.execute(
        update(SimulationSession)
        .where(
            SimulationSession.id == session.id,
            SimulationSession.status == "running",
            SimulationSession.current_phase_idx == idx,
        )
        .values(current_phase_idx=SimulationSession.current_phase_idx)
        .execution_options(synchronize_session=False)
    )
    if locked.rowcount:
        return
    await db.rollback()
    await db.refresh(session)
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    raise SimulationError(moved)


async def say(
    db: AsyncSession, session: SimulationSession, body: SayRequest
) -> dict:
    """교사 발화(source=user) → 대상 학생(없으면 전원) 반응."""
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    sid, idx = session.id, session.current_phase_idx
    if body.phase_idx not in (None, idx):
        # 다른 탭(또는 응답을 못 받은 앞선 요청)이 장면을 넘겼다. 보지 않은 장면에 쓰지 않는다 (#420)
        raise SimulationError("PHASE_NOT_CURRENT")
    stored = await _utterances(db, sid, idx)
    if not stored:
        raise SimulationError("PHASE_NOT_ENTERED")
    personas = await _personas(db, sid)
    target = body.target_persona_id
    if target is not None and target not in {p.id for p in personas}:
        raise SimulationError("UNKNOWN_PERSONA")
    pic = pictures.parse(body.picture)

    structured = {"source": "user"}
    if pic:
        structured["picture"] = {"file": pic.file, "mime": pic.mime}
    teacher = SimulationUtterance(
        session_id=sid,
        phase_idx=idx,
        speaker_type="teacher",
        target_persona_id=target,
        content=body.content,
        structured=structured,
    )
    names = {p.id: p.display_name for p in personas}
    phases = await _phases(db, sid)
    phase = phases[idx]
    history = await _utterances(db, sid)
    responders = [p for p in personas if target in (None, p.id)]
    prev = {p.id: _previous_understanding(stored, p.id) for p in responders}
    transcripts, images = await _student_views(
        session,
        stored + [teacher],
        names,
        responders,
        {id(teacher): pic.data} if pic else None,
    )
    results = await gemini.call_many(
        [
            student_call(
                p,
                phase,
                transcripts[p.id],
                prev[p.id],
                phases=phases,
                history=history,
                images=images[p.id],
            )
            for p in responders
        ]
    )
    if pic and all(r.blocked and r.parsed is None for r in results):
        # 새 그림 때문에 아무도 반응하지 못했다. 저장하면 이 국면의 뒤 턴에도 계속 붙는다 (#508)
        raise SimulationError("PICTURE_BLOCKED")
    await _lock_running(db, session, idx)

    saved = pictures.save(session, pic) if pic else None
    try:
        seq = await next_seq(db, sid)
        teacher.seq = seq
        db.add(teacher)
        db.add_all(
            student_utterance(
                sid,
                idx,
                seq + 1 + i,
                p,
                r,
                previous=prev[p.id],
                teacher=body.content,
                previous_artifact=_previous_artifact(stored, p.id),
                previous_utterance=_last_valid(stored, p.id).get("utterance")
                or "",
            )
            for i, (p, r) in enumerate(zip(responders, results))
        )
        await _commit_or_conflict(db)
    except BaseException:
        # 충돌·취소 포함: 행이 없으면 파일도 남기지 않는다 (#508)
        if saved:
            saved.unlink(missing_ok=True)
        raise
    new = [u for u in await _utterances(db, sid, idx) if u.seq >= seq]
    out = await _turn_result(db, sid, new)
    out["picture_notice"] = _picture_notice(responders, results, images)
    return out


def _system(session, seq, content, structured) -> SimulationUtterance:
    return SimulationUtterance(
        session_id=session.id,
        phase_idx=session.current_phase_idx,
        seq=seq,
        speaker_type="system",
        content=content,
        structured=structured,
    )


def _finish_now(session) -> None:
    session.status = "finished"
    # CURRENT_TIMESTAMP(created_at)와 같은 UTC naive
    session.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)


async def advance(
    db: AsyncSession, session: SimulationSession, mode, phase_idx=None
) -> dict:
    """agree(전원 동의일 때만) / skip(항상). 마지막 장면이면 종료."""
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    if phase_idx not in (None, session.current_phase_idx):
        # 보지 않은 장면을 넘기지 않는다. 이 뒤의 잠금이 같은 장면인지 다시 본다 (#420)
        raise SimulationError("PHASE_NOT_CURRENT")
    await _lock_running(db, session, session.current_phase_idx)
    if mode == "agree" and not (await _agreement(db, session.id))["all_agreed"]:
        raise SimulationError("NOT_ALL_AGREED")
    phases = await _phases(db, session.id)
    phase = phases[session.current_phase_idx]
    seq = await next_seq(db, session.id)
    if mode == "agree":
        rows = [
            _system(
                session,
                seq,
                (
                    f"{phase.name}: 전원 동의로 수업 마침"
                    if session.current_phase_idx + 1 >= len(phases)
                    else f"{phase.name}: 전원 동의로 다음 장면"
                ),
                {"type": "agree_advance"},
            )
        ]
    else:
        rows = [
            _system(session, seq, f"{phase.name}: 건너뜀", {"type": "skip"})
        ]
    next_phase = None
    if session.current_phase_idx + 1 < len(phases):
        session.current_phase_idx += 1
        p = phases[session.current_phase_idx]
        next_phase = {"idx": p.idx, **{f: getattr(p, f) for f in PHASE_FIELDS}}
    else:
        rows.append(
            _system(
                session,
                seq + 1,
                "수업 종료 (마지막 장면)",
                {"type": "end", "reason": "last_phase"},
            )
        )
        _finish_now(session)
    db.add_all(rows)
    await _commit_or_conflict(db)
    return {
        "status": session.status,
        "current_phase_idx": session.current_phase_idx,
        "next_phase": next_phase,
    }


async def finish(db: AsyncSession, session: SimulationSession) -> dict:
    """수업 종료 버튼: 시스템 end(finish) + finished."""
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    await _lock_running(db, session, session.current_phase_idx)
    seq = await next_seq(db, session.id)
    db.add(
        _system(session, seq, "수업 종료", {"type": "end", "reason": "finish"})
    )
    _finish_now(session)
    await _commit_or_conflict(db)
    return {"status": "finished"}


async def regenerate(
    db: AsyncSession, session: SimulationSession, persona_id: int
) -> dict:
    """현재 장면에서 파싱 실패한 마지막 반응을 같은 맥락으로 다시 만든다.

    그 행을 그대로 고친다(seq 유지, 교사 발화 없음, 발화 수 미포함).
    """
    if session.status == "finished":
        raise SimulationError("SESSION_FINISHED")
    sid, idx = session.id, session.current_phase_idx
    personas = await _personas(db, sid)
    if persona_id not in {p.id for p in personas}:
        raise SimulationError("UNKNOWN_PERSONA")
    stored = await _utterances(db, sid, idx)
    mine = [u for u in stored if u.persona_id == persona_id]
    if not mine or mine[-1].structured is not None:
        raise SimulationError("NOTHING_TO_REGENERATE")
    row = mine[-1]
    # 원래 호출의 맥락 = 그 반응을 부른 교사 발화까지
    asked = max(
        u.seq for u in stored if u.speaker_type == "teacher" and u.seq < row.seq
    )
    names = {p.id: p.display_name for p in personas}
    persona = next(p for p in personas if p.id == persona_id)
    phases = await _phases(db, sid)
    phase = phases[idx]
    prev = _previous_understanding(mine[:-1], persona_id)  # 실패한 그 행 제외
    # 실패한 행은 이번 장면이라 이전 장면 블록에 들어가지 않는다
    history = await _utterances(db, sid)
    # 원래 호출과 같은 대화 줄·제시 그림을 다시 만든다 (#508, #516)
    transcripts, images = await _student_views(
        session, [u for u in stored if u.seq <= asked], names, [persona]
    )
    [result] = await gemini.call_many(
        [
            student_call(
                persona,
                phase,
                transcripts[persona.id],
                prev,
                phases=phases,
                history=history,
                images=images[persona.id],
            )
        ]
    )
    await _lock_running(db, session, idx)

    fresh = student_utterance(
        sid,
        idx,
        row.seq,
        persona,
        result,
        first=len(mine) == 1,
        previous=prev,
        teacher=next(u.content for u in stored if u.seq == asked),
        previous_artifact=_previous_artifact(mine[:-1], persona_id),
        previous_utterance=_last_valid(mine[:-1], persona_id).get("utterance")
        or "",
    )
    for field in (
        "content",
        "structured",
        "model_name",
        "temperature",
        "latency_ms",
    ):
        setattr(row, field, getattr(fresh, field))
    await db.commit()
    await db.refresh(row)
    out = await _turn_result(db, sid, [row])
    out["picture_notice"] = _picture_notice([persona], [result], images)
    return out


async def list_sessions(
    db: AsyncSession, user_id: int, upload_id: int | None = None
) -> list[dict]:
    """내 세션만, 최신 먼저 (phase_split 승계와 같은 정렬)."""
    phase_count = (
        select(func.count(SimulationPhase.id))
        .where(SimulationPhase.session_id == SimulationSession.id)
        .scalar_subquery()
    )
    query = select(SimulationSession, phase_count).where(
        SimulationSession.user_id == user_id
    )
    if upload_id is not None:
        query = query.where(SimulationSession.upload_id == upload_id)
    rows = await db.execute(
        query.order_by(
            SimulationSession.created_at.desc(), SimulationSession.id.desc()
        )
    )
    return [
        {
            "id": s.id,
            "created_at": utc_iso(s.created_at),
            "persona_count": s.persona_count,
            "status": s.status,
            "has_feedback": s.feedback_json is not None,
            "upload_id": s.upload_id,
            "current_phase_idx": s.current_phase_idx,
            "phase_count": count,
        }
        for s, count in rows
    ]
