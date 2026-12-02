"""그림이 붙은 호출만 시간 초과를 한 번 다시 부른다 (#515)."""

import time
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors as genai_errors

from app.config import settings
from app.services.simulation import feedback, gemini
from app.services.simulation.llm_schemas import StudentReaction
from app.utils.gemini_retry import GeminiQuotaExhausted, GeminiServerOverloaded

from .conftest import _default_results
from .test_pictures import png
from .test_presented_picture import _api, _code, _create, _files, _rows, _say

# fake_gemini가 바꾸기 전의 실제 함수
_REAL_CALL_STRUCTURED = gemini.call_structured
IMAGES = [("[제시 그림 1]", png(), "image/png")]


def _timeout():
    return httpx.ReadTimeout("timed out")


def _status(code):
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, {"error": {"code": code, "message": "RAW-515"}})


class _Scripted:
    """가짜 generate_content. script = {system에 들어 있는 글: [예외 | None, ...]}.

    그 글이 system_instruction에 있는 호출마다 목록의 앞에서 하나씩 꺼내 쓴다.
    목록이 비었거나 None이면 스키마에 맞는 응답을 준다.
    """

    def __init__(self, script):
        self.script = {key: list(outs) for key, outs in script.items()}
        self.kw = []

    def generate_content(self, **kw):
        self.kw.append(kw)
        config = kw["config"]
        for key, outs in self.script.items():
            if key in config.system_instruction and outs:
                exc = outs.pop(0)
                if exc is not None:
                    raise exc
                break
        result = next(
            r
            for r in _default_results().values()
            if isinstance(r, config.response_schema)
        )
        return SimpleNamespace(
            text=result.model_dump_json(),
            parsed=None,
            prompt_feedback=None,
            candidates=[],
        )

    def calls(self, key=""):
        return sum(key in kw["config"].system_instruction for kw in self.kw)


@pytest.fixture
def scripted(monkeypatch):
    """실제 call_structured + 가짜 generate_content. 재시도 대기는 기록만 한다.

    _install 전까지는 fake_gemini가 남아 세션 생성·진입이 네트워크에 나가지 않는다.
    """
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)

    def _install(script=None):
        rec = _Scripted(script or {})
        rec.waits = waits
        monkeypatch.setattr(gemini, "call_structured", _REAL_CALL_STRUCTURED)
        monkeypatch.setattr(
            gemini, "_client", lambda: SimpleNamespace(models=rec)
        )
        return rec

    return _install


@pytest.fixture
def ready(client, teacher, make_upload, fake_gemini, tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "REPORTS_DIR", str(tmp_path / "reports"))
    make_upload(teacher)
    return client


def _call(images=()):
    return gemini.call_structured(
        "student", system="s", user="u", schema=StudentReaction, images=images
    )


# ===== call_structured =====


def test_image_call_retries_timeout_once(scripted):
    rec = scripted({"": [_timeout()]})
    result = _call(IMAGES)
    assert result.parsed is not None
    assert result.model == settings.GEMINI_SIM_IMAGE_MODEL
    assert rec.calls() == 2
    # 다시 부른 요청은 첫 요청과 같다(모델·그림·60초 제한)
    assert rec.kw[0] == rec.kw[1]
    assert rec.kw[1]["config"].http_options.timeout == 60_000
    assert rec.waits == []


def test_image_call_two_timeouts_raise_after_exactly_two_calls(scripted):
    rec = scripted({"": [_timeout()] * 5})
    with pytest.raises(httpx.ReadTimeout):
        _call(IMAGES)
    assert rec.calls() == 2


def test_plain_call_timeout_is_not_retried(scripted):
    rec = scripted({"": [_timeout()]})
    with pytest.raises(httpx.ReadTimeout):
        _call()
    assert rec.calls() == 1
    assert rec.kw[0]["contents"] == "u"
    assert rec.kw[0]["config"].http_options is None


@pytest.mark.parametrize(
    "code, raised",
    [(429, GeminiQuotaExhausted), (503, GeminiServerOverloaded)],
)
def test_image_call_429_5xx_retry_is_unchanged(scripted, code, raised):
    rec = scripted({"": [_status(code)] * 5})
    with pytest.raises(raised):
        _call(IMAGES)
    assert rec.calls() == 3
    assert rec.waits == [2.0, 4.0]


def test_image_call_timeout_does_not_add_5xx_attempts(scripted):
    """시간 초과 재시도는 429·5xx 3회와 따로 센다: 5xx는 그대로 3번째에서 끝난다."""
    rec = scripted({"": [_timeout(), _status(503), _status(503), _status(503)]})
    with pytest.raises(GeminiServerOverloaded):
        _call(IMAGES)
    assert rec.calls() == 4
    assert rec.waits == [2.0, 4.0]


def test_image_call_second_timeout_after_5xx_is_not_retried(scripted):
    """시간 초과는 호출 하나에 한 번만 다시 부른다(5xx 재시도 사이에 끼어도)."""
    rec = scripted({"": [_timeout(), _status(503), _timeout(), None]})
    with pytest.raises(httpx.ReadTimeout):
        _call(IMAGES)
    assert rec.calls() == 3


def test_latency_covers_the_retried_call(scripted, monkeypatch):
    rec = scripted({"": [_timeout()]})
    ticks = iter([10.0, 75.0])
    monkeypatch.setattr(time, "perf_counter", lambda: next(ticks))
    assert _call(IMAGES).latency_ms == 65_000
    assert rec.calls() == 2


def test_timeout_retry_is_logged_without_exception_text(scripted, caplog):
    scripted({"": [httpx.ReadTimeout("x-goog-api-key: SECRET-MARKER")]})
    with caplog.at_level("WARNING", logger=gemini.__name__):
        gemini.call_structured(
            "student",
            system="s",
            user="u",
            schema=StudentReaction,
            persona_key="42",
            images=IMAGES,
        )
    [message] = [r.getMessage() for r in caplog.records]
    assert "ReadTimeout" in message and "persona_key=42" in message
    assert "SECRET-MARKER" not in message


# ===== 발화·재생성·피드백 =====


def test_say_picture_timeout_once_then_success_is_stored(
    ready, scripted, sim_db
):
    sid, personas = _create(ready)
    before = len(_rows(sim_db, sid))
    slow = personas[1]["display_name"]
    rec = scripted({f'"가명": "{slow}"': [_timeout()]})

    r = _say(ready, sid, picture=png())
    assert r.status_code == 200
    teacher, *students = r.json()["utterances"]
    assert teacher["picture_url"]
    assert len(students) == len(personas)
    assert r.json()["failed_persona_ids"] == []
    assert {u["model_name"] for u in students} == {
        settings.GEMINI_SIM_IMAGE_MODEL
    }
    assert len(_rows(sim_db, sid)) == before + 1 + len(personas)
    assert len(_files()) == 1
    for p in personas:
        name = p["display_name"]
        assert rec.calls(f'"가명": "{name}"') == (2 if name == slow else 1)


def test_say_picture_two_timeouts_is_503_and_saves_nothing(
    ready, scripted, sim_db
):
    sid, personas = _create(ready)
    before = len(_rows(sim_db, sid))
    slow = personas[1]["display_name"]
    rec = scripted({f'"가명": "{slow}"': [_timeout()] * 5})

    r = _say(ready, sid, picture=png())
    assert r.status_code == 503
    assert _code(r) == "MODEL_TIMEOUT"
    assert r.headers["Retry-After"] == "30"
    assert rec.calls(f'"가명": "{slow}"') == 2
    assert rec.calls() == len(personas) + 1
    assert len(_rows(sim_db, sid)) == before
    assert _files() == []


def test_say_without_picture_timeout_is_unchanged(ready, scripted, sim_db):
    sid, personas = _create(ready)
    before = len(_rows(sim_db, sid))
    rec = scripted({"": [_timeout()] * 50})

    r = _say(ready, sid, content="그림 없는 발화")
    assert r.status_code == 503
    assert _code(r) == "MODEL_TIMEOUT"
    assert rec.calls() == len(personas)
    assert len(_rows(sim_db, sid)) == before


def test_regenerate_picture_timeout_once_then_success(
    ready, fake_gemini, scripted, sim_db
):
    sid, personas = _create(ready)
    failing = personas[2]
    fake_gemini.parse_fail.add(str(failing["source_record_id"]))
    r = _say(ready, sid, picture=png())
    assert r.json()["failed_persona_ids"] == [failing["id"]]
    rec = scripted({"": [_timeout()]})

    r = ready.post(_api(sid, "/regenerate"), json={"persona_id": failing["id"]})
    assert r.status_code == 200
    [fixed] = r.json()["utterances"]
    assert fixed["failed"] is False
    assert fixed["model_name"] == settings.GEMINI_SIM_IMAGE_MODEL
    assert rec.calls() == 2
    assert all(len(kw["contents"]) == 3 for kw in rec.kw)


def test_feedback_picture_timeout_once_then_success(ready, scripted):
    sid, _ = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    assert ready.post(_api(sid, "/finish")).status_code == 200
    rec = scripted({"": [_timeout()]})

    r = ready.post(_api(sid, "/feedback"))
    assert r.status_code == 200
    assert r.json()["model_name"] == settings.GEMINI_SIM_IMAGE_MODEL
    assert rec.calls() == 2
    assert ready.get(_api(sid)).json()["session"]["has_feedback"] is True
