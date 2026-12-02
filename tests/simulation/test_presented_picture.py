"""제시 그림: 발화·재생성·피드백 첨부, 모델 분기, 그림 주소 (#508)."""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types
from sqlalchemy import select

from app.config import settings
from app.dependencies import get_current_user
from app.main import app
from app.models.simulation_session import SimulationSession
from app.models.simulation_utterance import SimulationUtterance
from app.schemas.simulation import SayRequest
from app.services.simulation import feedback, gemini, session_service
from app.services.simulation.errors import SimulationError
from app.services.simulation.llm_schemas import (
    StudentReaction,
    UtteranceSuggestion,
)

from .conftest import run
from .test_pictures import b64, jpeg, png

# fake_gemini가 바꾸기 전의 실제 함수
_REAL_CALL_STRUCTURED = gemini.call_structured
NOTICE = "제시 그림 때문에 반응을 만들지 못했을 수 있습니다."
REACTION = StudentReaction(
    action="그림을 본다",
    utterance="세 조각 중에 가운데가 제일 커요.",
    artifact="",
    misconception="",
    ready_for_next=False,
    understanding=50,
    confidence=0.5,
    on_task=True,
)


def _create(client, n_phases=2):
    cands = client.get(
        "/api/simulation/candidates", params={"n": 4, "seed": 7}
    ).json()["candidates"]
    r = client.post(
        "/api/simulation/sessions",
        json={
            "personas": [
                {"ref": c["ref"], "pseudonym": c["pseudonym"]} for c in cands
            ],
            "phases": [
                {"name": f"장면{i}", "teacher_prompt": f"발문 {i}"}
                for i in range(n_phases)
            ],
        },
    )
    assert r.status_code == 201
    state = r.json()
    sid = state["session"]["id"]
    assert client.post(_api(sid, "/phases/0/enter")).status_code == 200
    return sid, state["personas"]


@pytest.fixture
def ready(client, teacher, make_upload, fake_gemini, tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "REPORTS_DIR", str(tmp_path / "reports"))
    make_upload(teacher)
    return client


def _api(sid, path=""):
    return f"/api/simulation/sessions/{sid}{path}"


def _code(r):
    return r.json()["detail"]["code"]


def _say(client, sid, content="이 그림을 보세요.", picture=None, target=None):
    body = {"content": content}
    if picture is not None:
        body["picture"] = (
            b64(picture) if isinstance(picture, bytes) else picture
        )
    if target is not None:
        body["target_persona_id"] = target
    return client.post(_api(sid, "/say"), json=body)


def _key(persona):
    return str(persona["source_record_id"])


def _rows(sim_db, sid):
    async def _go():
        async with sim_db() as db:
            return list(
                await db.scalars(
                    select(SimulationUtterance)
                    .where(SimulationUtterance.session_id == sid)
                    .order_by(SimulationUtterance.seq)
                )
            )

    return run(_go())


def _files():
    root = Path(settings.SIM_PICTURES_DIR)
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def _images_since(fake, start):
    """start 번째 호출부터 {persona_key: [라벨...]}."""
    return {
        key: [label for label, _, _ in images]
        for _, key, images in fake.images[start:]
    }


def _spy_users(monkeypatch, fake):
    """FakeGemini 앞에서 호출 인자를 기록한다."""
    seen = []

    def spy(kind, **kw):
        seen.append(kw)
        return fake(kind, **kw)

    monkeypatch.setattr(gemini, "call_structured", spy)
    return seen


class _Recorder:
    """실제 call_structured 뒤의 가짜 generate_content: 받은 kw를 기록한다."""

    def __init__(self, exc=None):
        self.kw, self.exc = [], exc

    def generate_content(self, **kw):
        self.kw.append(kw)
        if self.exc:
            raise self.exc
        return SimpleNamespace(
            text=REACTION.model_dump_json(),
            parsed=None,
            prompt_feedback=None,
            candidates=[],
        )


@pytest.fixture
def recorder(monkeypatch):
    """_install 전까지는 fake_gemini가 남아 세션 생성·진입이 네트워크에 나가지 않는다."""
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def _install(exc=None):
        rec = _Recorder(exc)
        monkeypatch.setattr(gemini, "call_structured", _REAL_CALL_STRUCTURED)
        monkeypatch.setattr(
            gemini, "_client", lambda: SimpleNamespace(models=rec)
        )
        return rec

    return _install


# ===== 그림이 contents에 들어가는 범위 =====


def test_say_picture_reaches_each_persona_contents(ready, recorder):
    sid, personas = _create(ready)
    rec = recorder()
    pic = png(30, 20)

    r = _say(ready, sid, picture=pic)
    assert r.status_code == 200
    assert len(rec.kw) == len(personas)
    for kw in rec.kw:
        contents = kw["contents"]
        assert isinstance(contents, list)
        assert "교사(전체): 이 그림을 보세요. (제시 그림 1)" in contents[0]
        assert contents[1] == "[제시 그림 1]"
        assert contents[2].inline_data.data == pic
        assert contents[2].inline_data.mime_type == "image/png"
        assert len(contents) == 3


def test_later_turn_in_phase_reattaches_and_marks_line(ready, recorder):
    sid, personas = _create(ready)
    rec = recorder()
    pic = jpeg(40, 30)
    assert _say(ready, sid, picture=pic).status_code == 200

    assert _say(ready, sid, content="가운데 조각은요?").status_code == 200
    later = rec.kw[len(personas) :]
    assert len(later) == len(personas)
    for kw in later:
        user, label, part = kw["contents"]
        assert "교사(전체): 이 그림을 보세요. (제시 그림 1)" in user
        assert "교사(전체): 가운데 조각은요?" in user
        assert "가운데 조각은요? (제시 그림" not in user
        assert label == "[제시 그림 1]"
        assert part.inline_data.data == pic
        assert part.inline_data.mime_type == "image/jpeg"


def test_next_phase_calls_have_no_picture(ready, fake_gemini):
    sid, _ = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    start = len(fake_gemini.images)
    assert (
        ready.post(_api(sid, "/advance"), json={"mode": "skip"}).status_code
        == 200
    )
    assert ready.post(_api(sid, "/phases/1/enter")).status_code == 200
    assert _say(ready, sid, content="다음 질문").status_code == 200

    later = fake_gemini.images[start:]
    assert len(later) == 8
    assert all(images == () for _, _, images in later)


def test_one_on_one_picture_only_for_target(ready, fake_gemini):
    sid, personas = _create(ready)
    target = personas[1]
    start = len(fake_gemini.images)
    r = _say(ready, sid, picture=png(), target=target["id"])
    assert r.status_code == 200
    assert _images_since(fake_gemini, start) == {
        _key(target): ["[제시 그림 1]"]
    }

    start = len(fake_gemini.images)
    assert _say(ready, sid, content="모두 보세요").status_code == 200
    got = _images_since(fake_gemini, start)
    assert got == {
        _key(p): (["[제시 그림 1]"] if p is target else []) for p in personas
    }


def test_only_three_most_recent_pictures(ready, fake_gemini, monkeypatch):
    sid, personas = _create(ready)
    pics = [png(10 + i, 10) for i in range(4)]
    for i, pic in enumerate(pics):
        assert (
            _say(ready, sid, content=f"그림 {i + 1}", picture=pic).status_code
            == 200
        )

    seen = _spy_users(monkeypatch, fake_gemini)
    start = len(fake_gemini.images)
    assert _say(ready, sid, content="정리해 봅시다").status_code == 200
    for _, _, images in fake_gemini.images[start:]:
        assert [label for label, _, _ in images] == [
            "[제시 그림 2]",
            "[제시 그림 3]",
            "[제시 그림 4]",
        ]
        assert [data for _, data, _ in images] == pics[1:]
    for kw in seen:
        # 상한 밖 그림 줄에는 번호를 달지 않는다 (#516)
        assert "교사(전체): 그림 1 (지금은 볼 수 없는 그림)" in kw["user"]
        assert "(제시 그림 1)" not in kw["user"]
        for n in range(2, 5):
            assert f"교사(전체): 그림 {n} (제시 그림 {n})" in kw["user"]


def test_regenerate_reattaches_picture(ready, fake_gemini):
    sid, personas = _create(ready)
    failing = personas[2]
    fake_gemini.parse_fail.add(_key(failing))
    pic = png(12, 12)
    r = _say(ready, sid, picture=pic)
    assert r.json()["failed_persona_ids"] == [failing["id"]]

    fake_gemini.parse_fail.clear()
    start = len(fake_gemini.images)
    r = ready.post(_api(sid, "/regenerate"), json={"persona_id": failing["id"]})
    assert r.status_code == 200
    [(kind, key, images)] = fake_gemini.images[start:]
    assert (kind, key) == ("student", _key(failing))
    assert [(label, data) for label, data, _ in images] == [
        ("[제시 그림 1]", pic)
    ]
    assert r.json()["utterances"][0]["model_name"] == "fake-image-model"


# ===== 피드백 =====


def _finish(client, sid):
    assert client.post(_api(sid, "/finish")).status_code == 200


def test_feedback_attaches_pictures_and_names_utterance(
    ready, fake_gemini, monkeypatch
):
    sid, personas = _create(ready)
    pic = png(20, 20)
    r = _say(ready, sid, content="이 그림의 조각을 보세요.", picture=pic)
    seq = r.json()["utterances"][0]["seq"]
    _finish(ready, sid)

    seen = _spy_users(monkeypatch, fake_gemini)
    start = len(fake_gemini.images)
    r = ready.post(_api(sid, "/feedback"))
    assert r.status_code == 200
    [(kind, _, images)] = fake_gemini.images[start:]
    assert kind == "feedback"
    assert [(label, data, mime) for label, data, mime in images] == [
        (f"[제시 그림 #{seq}]", pic, "image/png")
    ]
    assert (
        f"교사(전체) #{seq}: 이 그림의 조각을 보세요. (제시 그림 #{seq})"
        in seen[0]["user"]
    )
    assert r.json()["model_name"] == "fake-image-model"


def test_feedback_attaches_ten_most_recent(ready, fake_gemini):
    sid, _ = _create(ready)
    seqs = []
    for i in range(11):
        r = _say(ready, sid, content=f"그림 {i}", picture=png(10 + i, 10))
        seqs.append(r.json()["utterances"][0]["seq"])
    _finish(ready, sid)

    start = len(fake_gemini.images)
    assert ready.post(_api(sid, "/feedback")).status_code == 200
    [(_, _, images)] = fake_gemini.images[start:]
    assert [label for label, _, _ in images] == [
        f"[제시 그림 #{s}]" for s in seqs[1:]
    ]


def test_feedback_without_pictures_has_no_images(ready, fake_gemini):
    sid, _ = _create(ready)
    assert _say(ready, sid, content="그림 없이").status_code == 200
    _finish(ready, sid)
    start = len(fake_gemini.images)
    r = ready.post(_api(sid, "/feedback"))
    assert r.status_code == 200
    assert fake_gemini.images[start:] == [("feedback", None, ())]
    assert r.json()["model_name"] == "fake-model"


def test_feedback_blocked_with_pictures_retries_without(
    ready, fake_gemini, monkeypatch
):
    sid, _ = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    _finish(ready, sid)

    def blocked_with_images(kind, **kw):
        # 그림이 붙은 호출만 막힌다
        if kw.get("images"):
            fake_gemini.blocked.add("feedback")
        else:
            fake_gemini.blocked.discard("feedback")
        return fake_gemini(kind, **kw)

    monkeypatch.setattr(gemini, "call_structured", blocked_with_images)
    start = len(fake_gemini.images)
    r = ready.post(_api(sid, "/feedback"))
    assert r.status_code == 200
    calls = fake_gemini.images[start:]
    assert [len(images) for _, _, images in calls] == [1, 0]
    assert r.json()["model_name"] == "fake-model"


# ===== 모델 분기 (가짜 클라이언트에서 model·config 확인) =====


def test_routing_image_call_model_thinking_timeout(recorder):
    rec = recorder()
    result = gemini.call_structured(
        "student",
        system="s",
        user="usr",
        schema=StudentReaction,
        images=[("[제시 그림 1]", png(), "image/png")],
    )
    [kw] = rec.kw
    assert kw["model"] == settings.GEMINI_SIM_IMAGE_MODEL == "gemini-4-hydrogen"
    assert kw["contents"][:2] == ["usr", "[제시 그림 1]"]
    config = kw["config"]
    assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert config.http_options.timeout == settings.GEMINI_SIM_IMAGE_TIMEOUT_MS
    assert config.http_options.timeout == 60_000
    assert result.model == settings.GEMINI_SIM_IMAGE_MODEL
    assert result.parsed is not None
    assert result.blocked is False


def test_routing_plain_call_is_unchanged(recorder):
    rec = recorder()
    result = gemini.call_structured(
        "student", system="s", user="usr", schema=StudentReaction
    )
    [kw] = rec.kw
    assert kw["model"] == settings.GEMINI_SIM_MODEL
    assert kw["contents"] == "usr"
    assert kw["config"].thinking_config is None
    assert kw["config"].http_options is None
    assert result.model == settings.GEMINI_SIM_MODEL


def test_routing_blocked_response_is_marked(recorder):
    rec = recorder()
    rec.generate_content = lambda **kw: SimpleNamespace(
        text="",
        parsed=None,
        prompt_feedback=SimpleNamespace(
            block_reason=SimpleNamespace(name="OTHER")
        ),
        candidates=[],
    )
    result = gemini.call_structured(
        "student",
        system="s",
        user="usr",
        schema=StudentReaction,
        images=[("[제시 그림 1]", png(), "image/png")],
    )
    assert result.blocked is True and result.parsed is None


def test_routing_image_timeout_is_retried_once(ready, recorder, sim_db):
    sid, personas = _create(ready)
    before = len(_rows(sim_db, sid))
    rec = recorder(httpx.ReadTimeout("timed out"))

    r = _say(ready, sid, picture=png())
    assert r.status_code == 503
    assert _code(r) == "MODEL_TIMEOUT"
    # 그림 호출은 시간 초과를 한 번만 다시 부른다 (#515)
    assert len(rec.kw) == 2 * len(personas)
    assert len(_rows(sim_db, sid)) == before
    assert _files() == []


def test_stored_rows_record_model_used(ready, fake_gemini):
    sid, _ = _create(ready)
    r = _say(ready, sid, picture=png())
    students = [
        u for u in r.json()["utterances"] if u["speaker_type"] == "student"
    ]
    assert {u["model_name"] for u in students} == {"fake-image-model"}

    assert (
        ready.post(_api(sid, "/advance"), json={"mode": "skip"}).status_code
        == 200
    )
    r = ready.post(_api(sid, "/phases/1/enter"))
    students = [
        u for u in r.json()["utterances"] if u["speaker_type"] == "student"
    ]
    assert {u["model_name"] for u in students} == {"fake-model"}
    r = _say(ready, sid, content="다음")
    students = [
        u for u in r.json()["utterances"] if u["speaker_type"] == "student"
    ]
    assert {u["model_name"] for u in students} == {"fake-model"}


# ===== 거절 (4xx, 아무것도 남기지 않음) =====


def _assert_nothing_saved(sim_db, sid, before, fake_gemini, calls_before):
    assert len(_rows(sim_db, sid)) == before
    assert _files() == []
    assert fake_gemini.count() == calls_before


@pytest.mark.parametrize("content", ["", "   "])
def test_picture_without_text_is_422(ready, fake_gemini, sim_db, content):
    sid, _ = _create(ready)
    before, calls = len(_rows(sim_db, sid)), fake_gemini.count()
    r = _say(ready, sid, content=content, picture=png())
    assert r.status_code == 422
    _assert_nothing_saved(sim_db, sid, before, fake_gemini, calls)


@pytest.mark.parametrize(
    "data",
    [
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00;",
        b"%PDF-1.4\n%%EOF\n",
        b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="3"/>',
        png()[:20],
    ],
)
def test_bad_type_is_422(ready, fake_gemini, sim_db, data):
    sid, _ = _create(ready)
    before, calls = len(_rows(sim_db, sid)), fake_gemini.count()
    r = _say(ready, sid, picture=data)
    assert r.status_code == 422
    assert _code(r) == "PICTURE_INVALID"
    _assert_nothing_saved(sim_db, sid, before, fake_gemini, calls)


@pytest.mark.parametrize("over", ["side", "bytes"])
def test_too_large_is_422(ready, fake_gemini, sim_db, monkeypatch, over):
    sid, _ = _create(ready)
    before, calls = len(_rows(sim_db, sid)), fake_gemini.count()
    data = png(769, 10) if over == "side" else png()
    if over == "bytes":
        monkeypatch.setattr(settings, "SIM_PICTURE_MAX_BYTES", len(data) - 1)
    r = _say(ready, sid, picture=data)
    assert r.status_code == 422
    assert _code(r) == "PICTURE_INVALID"
    _assert_nothing_saved(sim_db, sid, before, fake_gemini, calls)


def test_two_pictures_is_422(ready, fake_gemini, sim_db):
    sid, _ = _create(ready)
    before, calls = len(_rows(sim_db, sid)), fake_gemini.count()
    r = _say(ready, sid, picture=[b64(png()), b64(png())])
    assert r.status_code == 422
    _assert_nothing_saved(sim_db, sid, before, fake_gemini, calls)


# ===== 그림 주소 =====


def _picture_url(client, sid, **kw):
    r = _say(client, sid, **kw)
    assert r.status_code == 200
    return r.json()["utterances"][0]["picture_url"]


def test_route_owner_gets_bytes_and_mime(ready):
    sid, _ = _create(ready)
    pic = jpeg(30, 30)
    url = _picture_url(ready, sid, picture=pic)
    r = ready.get(url)
    assert r.status_code == 200
    assert r.content == pic
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, no-store"


def test_route_admin_gets_any(ready, as_user, admin):
    sid, _ = _create(ready)
    pic = png()
    url = _picture_url(ready, sid, picture=pic)
    as_user(admin)
    r = ready.get(url)
    assert r.status_code == 200 and r.content == pic


def test_route_other_user_404(ready, as_user, other_teacher):
    sid, _ = _create(ready)
    url = _picture_url(ready, sid, picture=png())
    as_user(other_teacher)
    r = ready.get(url)
    assert r.status_code == 404
    assert _code(r) == "SESSION_NOT_FOUND"


def test_route_anonymous_401(ready):
    sid, _ = _create(ready)
    url = _picture_url(ready, sid, picture=png())
    app.dependency_overrides.pop(get_current_user)
    assert ready.get(url).status_code == 401


def test_route_wrong_session_or_no_picture_404(ready, sim_db):
    sid, _ = _create(ready)
    url = _picture_url(ready, sid, picture=png())
    plain = _say(ready, sid, content="그림 없음").json()["utterances"]
    sid2, _ = _create(ready)
    uid = url.rstrip("/").split("/")[-2]

    for bad in (
        _api(sid2, f"/utterances/{uid}/picture"),  # 다른 세션의 발화
        _api(
            sid, f"/utterances/{plain[0]['id']}/picture"
        ),  # 그림 없는 교사 발화
        _api(sid, f"/utterances/{plain[1]['id']}/picture"),  # 학생 발화
        _api(sid, "/utterances/999999/picture"),
    ):
        r = ready.get(bad)
        assert r.status_code == 404, bad
        assert _code(r) == "PICTURE_NOT_FOUND"

    # 저장된 파일 이름이 규칙을 벗어나면 경로를 만들지 않는다
    async def _tamper():
        async with sim_db() as db:
            row = await db.get(SimulationUtterance, int(uid))
            row.structured = {
                "source": "user",
                "picture": {"file": "../../x.png", "mime": "image/png"},
            }
            await db.commit()

    run(_tamper())
    # 규칙 검사가 빠지면 실제로 읽히도록 탈출 경로에 미끼 파일을 둔다 (#508)
    decoy = Path(settings.SIM_PICTURES_DIR) / "x.png"
    decoy.write_bytes(png())
    r = ready.get(url)
    assert r.status_code == 404 and _code(r) == "PICTURE_NOT_FOUND"


def test_route_missing_file_404(ready):
    sid, _ = _create(ready)
    url = _picture_url(ready, sid, picture=png())
    [f] = _files()
    f.unlink()
    r = ready.get(url)
    assert r.status_code == 404 and _code(r) == "PICTURE_NOT_FOUND"


def test_turn_and_state_carry_picture_url(ready):
    sid, _ = _create(ready)
    r = _say(ready, sid, picture=png())
    teacher, *students = r.json()["utterances"]
    url = _api(sid, f"/utterances/{teacher['id']}/picture")
    assert teacher["picture_url"] == url
    assert teacher["structured"]["source"] == "user"
    assert all(u["picture_url"] is None for u in students)

    state = ready.get(_api(sid)).json()
    by_id = {u["id"]: u for u in state["utterances"]}
    assert by_id[teacher["id"]]["picture_url"] == url
    assert sum(u["picture_url"] is not None for u in state["utterances"]) == 1


# ===== 차단·실패 =====


def test_blocked_picture_call_adds_notice(ready, fake_gemini):
    sid, personas = _create(ready)
    fake_gemini.blocked.add(_key(personas[0]))

    r = _say(ready, sid, picture=png())
    assert r.status_code == 200
    assert r.json()["picture_notice"] == NOTICE
    assert r.json()["failed_persona_ids"] == [personas[0]["id"]]

    # 그림 없는 장면의 차단은 안내하지 않는다 (번안 호출도 같은 키라 세션을 만든 뒤에 막는다)
    fake_gemini.blocked = set()
    sid2, personas2 = _create(ready)
    fake_gemini.blocked = {_key(personas2[0])}
    r = _say(ready, sid2, content="그림 없음")
    assert r.status_code == 200
    assert r.json()["picture_notice"] is None
    assert r.json()["failed_persona_ids"] == [personas2[0]["id"]]

    # 그림이 붙었어도 차단이 아닌 파싱 실패는 안내하지 않는다
    fake_gemini.blocked = set()
    fake_gemini.parse_fail.add(_key(personas2[1]))
    r = _say(ready, sid2, picture=png())
    assert r.status_code == 200
    assert r.json()["picture_notice"] is None


def test_all_blocked_new_picture_is_422_and_saves_nothing(
    ready, fake_gemini, sim_db
):
    sid, personas = _create(ready)
    fake_gemini.blocked.add("student")
    before, calls = len(_rows(sim_db, sid)), fake_gemini.count()

    r = _say(ready, sid, picture=png())
    assert r.status_code == 422
    assert _code(r) == "PICTURE_BLOCKED"
    assert r.json()["detail"]["message"] == (
        "이 그림으로는 학생 반응을 만들지 못했습니다. 다른 그림으로 다시 보내 주세요."
    )
    assert fake_gemini.count() == calls + len(personas)
    assert len(_rows(sim_db, sid)) == before
    assert _files() == []

    # 새 그림이 없는 발화의 전원 차단은 지금처럼 실패 행이 된다
    r = _say(ready, sid, content="그림 없음")
    assert r.status_code == 200
    assert len(r.json()["failed_persona_ids"]) == len(personas)


def test_conflict_or_model_error_leaves_no_file(
    ready, fake_gemini, sim_db, monkeypatch
):
    sid, personas = _create(ready)
    before = len(_rows(sim_db, sid))

    fake_gemini.overload.add("student")
    r = _say(ready, sid, picture=png())
    assert r.status_code == 503
    assert _files() == []
    fake_gemini.overload.clear()

    async def conflict(db):
        await db.rollback()
        raise SimulationError("CONFLICT_RETRY")

    monkeypatch.setattr(session_service, "_commit_or_conflict", conflict)
    r = _say(ready, sid, picture=png())
    assert r.status_code == 409
    assert _code(r) == "CONFLICT_RETRY"
    assert _files() == []
    assert len(_rows(sim_db, sid)) == before


def test_cancel_after_file_written_leaves_no_file(
    ready, fake_gemini, sim_db, monkeypatch
):
    """파일을 쓴 뒤 커밋 전에 요청이 취소되면 행도 파일도 남지 않는다 (#508)."""
    sid, _ = _create(ready)
    before = len(_rows(sim_db, sid))

    async def _go():
        reached = asyncio.Event()

        async def hang(db):
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(session_service, "_commit_or_conflict", hang)
        async with sim_db() as db:
            session = await db.get(SimulationSession, sid)
            body = SayRequest(content="이 그림을 보세요.", picture=b64(png()))
            task = asyncio.create_task(session_service.say(db, session, body))
            await reached.wait()
            assert len(_files()) == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    run(_go())
    assert _files() == []
    assert len(_rows(sim_db, sid)) == before


def test_missing_file_is_skipped_not_fatal(ready, fake_gemini):
    sid, personas = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    [f] = _files()
    f.unlink()

    start = len(fake_gemini.images)
    r = _say(ready, sid, content="계속")
    assert r.status_code == 200
    assert r.json()["failed_persona_ids"] == []
    assert all(images == () for _, _, images in fake_gemini.images[start:])


def test_plain_say_is_unchanged(ready, fake_gemini, monkeypatch):
    sid, _ = _create(ready)
    seen = _spy_users(monkeypatch, fake_gemini)
    r = _say(ready, sid, content="그림 없는 발화")
    assert r.status_code == 200
    body = r.json()
    assert all("images" not in kw for kw in seen)
    teacher = body["utterances"][0]
    assert teacher["structured"] == {"source": "user"}
    assert all(u["picture_url"] is None for u in body["utterances"])
    assert body["picture_notice"] is None
    assert all("(제시 그림" not in kw["user"] for kw in seen)


# ===== 읽을 수 없는 그림 (Gemini 400) =====

_RAW = "RAW-SDK-MESSAGE-508"


def _bad_request():
    return genai_errors.ClientError(
        400, {"error": {"code": 400, "message": _RAW}}
    )


def _reject_images(monkeypatch, fake):
    """그림이 붙은 호출만 400으로 거절한다."""

    def call(kind, **kw):
        if kw.get("images"):
            raise _bad_request()
        return fake(kind, **kw)

    monkeypatch.setattr(gemini, "call_structured", call)


UNREADABLE = "제시 그림을 읽을 수 없습니다. 다른 그림으로 다시 보내 주세요."


def test_unreadable_picture_is_422_and_saves_nothing(
    ready, fake_gemini, sim_db, monkeypatch, caplog
):
    sid, _ = _create(ready)
    before = len(_rows(sim_db, sid))
    _reject_images(monkeypatch, fake_gemini)

    r = _say(ready, sid, picture=png())
    assert r.status_code == 422
    assert _code(r) == "PICTURE_UNREADABLE"
    assert r.json()["detail"]["message"] == UNREADABLE
    assert len(_rows(sim_db, sid)) == before
    assert _files() == []
    assert "ClientError" in caplog.text and "400" in caplog.text
    assert _RAW not in caplog.text


def test_regenerate_unreadable_picture_is_422(
    ready, fake_gemini, sim_db, monkeypatch
):
    sid, personas = _create(ready)
    failing = personas[2]
    fake_gemini.parse_fail.add(_key(failing))
    assert _say(ready, sid, picture=png()).status_code == 200
    fake_gemini.parse_fail.clear()
    rows = [(u.seq, u.content, u.structured) for u in _rows(sim_db, sid)]
    _reject_images(monkeypatch, fake_gemini)

    r = ready.post(_api(sid, "/regenerate"), json={"persona_id": failing["id"]})
    assert r.status_code == 422
    assert _code(r) == "PICTURE_UNREADABLE"
    assert [
        (u.seq, u.content, u.structured) for u in _rows(sim_db, sid)
    ] == rows


def test_plain_call_400_is_unchanged(monkeypatch):
    def call(kind, **kw):
        raise _bad_request()

    monkeypatch.setattr(gemini, "call_structured", call)
    plain = {"kind": "student", "system": "s", "user": "u", "schema": None}
    with pytest.raises(genai_errors.ClientError):
        run(gemini.call_many([plain]))
    with pytest.raises(SimulationError) as e:
        run(
            gemini.call_many(
                [plain | {"images": [("[제시 그림 1]", b"x", "image/png")]}]
            )
        )
    assert e.value.code == "PICTURE_UNREADABLE"


def test_non_400_with_pictures_is_unchanged(monkeypatch):
    """400이 아닌 거절(403 등)은 그림이 붙어도 그대로 올라간다 (#508)."""

    def call(kind, **kw):
        raise genai_errors.ClientError(
            403, {"error": {"code": 403, "message": _RAW}}
        )

    monkeypatch.setattr(gemini, "call_structured", call)
    pictured = {
        "kind": "student",
        "system": "s",
        "user": "u",
        "schema": None,
        "images": [("[제시 그림 1]", b"x", "image/png")],
    }
    with pytest.raises(genai_errors.ClientError) as e:
        run(gemini.call_many([pictured]))
    assert e.value.code == 403


def test_feedback_400_with_pictures_retries_without(
    ready, fake_gemini, monkeypatch
):
    sid, _ = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    _finish(ready, sid)
    _reject_images(monkeypatch, fake_gemini)

    start = len(fake_gemini.images)
    r = ready.post(_api(sid, "/feedback"))
    assert r.status_code == 200
    assert fake_gemini.images[start:] == [("feedback", None, ())]
    assert r.json()["model_name"] == "fake-model"


# ===== Markdown 내보내기 (#510) =====


def test_admin_markdown_marks_picture_without_address(
    ready, fake_gemini, sim_db, as_user, admin
):
    sid, _ = _create(ready)
    said = "이 그림의 조각을 보세요."
    r = _say(ready, sid, content=said, picture=png(20, 20))
    seq = r.json()["utterances"][0]["seq"]
    assert _say(ready, sid, content="그림 없는 발화").status_code == 200
    _finish(ready, sid)
    fake_gemini.results["feedback"] = fake_gemini.results[
        "feedback"
    ].model_copy(
        update={
            "utterance_suggestions": [
                UtteranceSuggestion(
                    phase_idx=0,
                    actual="요약문",
                    suggested="무엇이 보이나요?",
                    intent="관찰",
                    teacher_seq=seq,
                )
            ]
        }
    )
    assert ready.post(_api(sid, "/feedback")).status_code == 200
    [file] = [f.name for f in _files()]

    as_user(admin)
    r = ready.get(f"/admin/api/simulation/sessions/{sid}/download")
    assert r.status_code == 200
    lines = r.text.splitlines()
    assert f"- **교사**: {said} {feedback.PICTURE_MARK}" in lines
    assert f"- 실제 발화: {said} {feedback.PICTURE_MARK}" in lines
    assert "- **교사**: 그림 없는 발화" in lines
    assert r.text.count(feedback.PICTURE_MARK) == 2
    for leak in ("/picture", "/api/", file, file.split(".")[0]):
        assert leak not in r.text, leak
