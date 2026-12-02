"""대화 줄의 (제시 그림 N)은 그 학생 호출에 붙는 그림에만 단다 (#516)."""

import re

import pytest

from app.services.simulation import feedback, session_service

from .test_pictures import png
from .test_presented_picture import (
    _api,
    _create,
    _files,
    _key,
    _rows,
    _say,
    _spy_users,
)

MARK = re.compile(r"\(제시 그림 (\d+)\)")
LABEL = re.compile(r"\[제시 그림 (\d+)\]")
ELSEWHERE = "(다른 학생에게만 보여 준 그림)"
UNSEEN = "(지금은 볼 수 없는 그림)"


@pytest.fixture
def ready(client, teacher, make_upload, fake_gemini, tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "REPORTS_DIR", str(tmp_path / "reports"))
    make_upload(teacher)
    return client


def _line(kw, start):
    """대화 줄 가운데 start로 시작하는 한 줄."""
    [line] = [x for x in kw["user"].splitlines() if x.startswith(start)]
    return line


def _labels(kw):
    return [label for label, _, _ in kw.get("images", ())]


def _by_key(seen, start=0):
    return {kw["persona_key"]: kw for kw in seen[start:]}


def _assert_marks_are_attachments(kw):
    """번호 표시의 번호 = 첨부 라벨의 번호 (순서까지)."""
    assert MARK.findall(kw["user"]) == [
        LABEL.fullmatch(label).group(1) for label in _labels(kw)
    ]


def test_one_on_one_picture_is_numbered_only_for_its_target(
    ready, fake_gemini, monkeypatch
):
    sid, personas = _create(ready)
    seen = _spy_users(monkeypatch, fake_gemini)
    target = personas[1]
    name = target["display_name"]
    said = f"교사({name}에게): 이 그림을 보세요."
    assert (
        _say(ready, sid, picture=png(), target=target["id"]).status_code == 200
    )
    [kw] = seen
    assert _line(kw, said) == f"{said} (제시 그림 1)"
    assert _labels(kw) == ["[제시 그림 1]"]

    r = _say(ready, sid, content="모두 말해 볼까요?")
    assert r.status_code == 200
    calls = _by_key(seen, 1)
    assert len(calls) == len(personas)
    models = {
        u["persona_id"]: u["model_name"]
        for u in r.json()["utterances"]
        if u["speaker_type"] == "student"
    }
    for p in personas:
        kw = calls[_key(p)]
        if p is target:
            assert _line(kw, said) == f"{said} (제시 그림 1)"
            assert _labels(kw) == ["[제시 그림 1]"]
            assert models[p["id"]] == "fake-image-model"
        else:
            assert _line(kw, said) == f"{said} {ELSEWHERE}"
            assert "(제시 그림" not in kw["user"]
            assert "images" not in kw
            assert models[p["id"]] == "fake-model"
        assert "모두 말해 볼까요? (" not in kw["user"]


def test_cap_is_counted_per_student(ready, fake_gemini, monkeypatch):
    """전체 그림 3장 + 한 학생 1:1 그림 1장: 그 학생만 첫 그림이 상한 밖이다."""
    sid, personas = _create(ready)
    target = personas[0]
    for i in range(3):
        r = _say(
            ready, sid, content=f"전체 그림 {i + 1}", picture=png(10 + i, 10)
        )
        assert r.status_code == 200
    r = _say(
        ready, sid, content="혼자 볼 그림", picture=png(), target=target["id"]
    )
    assert r.status_code == 200

    seen = _spy_users(monkeypatch, fake_gemini)
    assert _say(ready, sid, content="정리해 봅시다").status_code == 200
    calls = _by_key(seen)
    alone = f"교사({target['display_name']}에게): 혼자 볼 그림"
    for p in personas:
        kw = calls[_key(p)]
        first = _line(kw, "교사(전체): 전체 그림 1")
        if p is target:
            assert first.endswith(f"전체 그림 1 {UNSEEN}")
            assert _line(kw, alone) == f"{alone} (제시 그림 4)"
            assert _labels(kw) == [f"[제시 그림 {n}]" for n in (2, 3, 4)]
        else:
            assert first.endswith("전체 그림 1 (제시 그림 1)")
            assert _line(kw, alone) == f"{alone} {ELSEWHERE}"
            assert _labels(kw) == [f"[제시 그림 {n}]" for n in (1, 2, 3)]
        _assert_marks_are_attachments(kw)


def test_regenerate_marks_like_the_original_call(
    ready, fake_gemini, monkeypatch
):
    sid, personas = _create(ready)
    target, failing = personas[0], personas[2]
    said = f"교사({target['display_name']}에게): 이 그림을 보세요."
    assert (
        _say(ready, sid, picture=png(), target=target["id"]).status_code == 200
    )
    fake_gemini.parse_fail.add(_key(failing))
    r = _say(ready, sid, content="모두 말해 볼까요?")
    assert r.json()["failed_persona_ids"] == [failing["id"]]
    fake_gemini.parse_fail.clear()

    seen = _spy_users(monkeypatch, fake_gemini)
    r = ready.post(_api(sid, "/regenerate"), json={"persona_id": failing["id"]})
    assert r.status_code == 200
    [kw] = seen
    assert kw["persona_key"] == _key(failing)
    assert _line(kw, said) == f"{said} {ELSEWHERE}"
    assert "(제시 그림" not in kw["user"]
    assert "images" not in kw
    assert r.json()["utterances"][0]["model_name"] == "fake-model"


def test_missing_file_is_marked_unseen_and_numbers_stay(
    ready, fake_gemini, monkeypatch
):
    sid, personas = _create(ready)
    assert (
        _say(ready, sid, content="첫 그림", picture=png(10, 10)).status_code
        == 200
    )
    [first] = _files()
    assert (
        _say(ready, sid, content="둘째 그림", picture=png(11, 10)).status_code
        == 200
    )
    first.unlink()

    seen = _spy_users(monkeypatch, fake_gemini)
    assert _say(ready, sid, content="계속").status_code == 200
    assert len(seen) == len(personas)
    for kw in seen:
        assert f"교사(전체): 첫 그림 {UNSEEN}" in kw["user"].splitlines()
        assert "교사(전체): 둘째 그림 (제시 그림 2)" in kw["user"].splitlines()
        assert _labels(kw) == ["[제시 그림 2]"]
        _assert_marks_are_attachments(kw)


def test_number_marks_equal_attached_labels_in_every_call(
    ready, fake_gemini, monkeypatch
):
    """1:1·상한 밖·파일 없음이 섞인 장면의 모든 학생 호출(발화·재생성)."""
    sid, personas = _create(ready)
    seen = _spy_users(monkeypatch, fake_gemini)
    a, b, failing = personas[0], personas[1], personas[3]
    assert (
        _say(
            ready, sid, content="A만", picture=png(10, 10), target=a["id"]
        ).status_code
        == 200
    )
    assert (
        _say(
            ready, sid, content="B만", picture=png(11, 10), target=b["id"]
        ).status_code
        == 200
    )
    for i in range(4):
        r = _say(ready, sid, content=f"전체 {i}", picture=png(12 + i, 10))
        assert r.status_code == 200
    sorted(_files(), key=lambda f: f.stat().st_mtime_ns)[-1].unlink()
    fake_gemini.parse_fail.add(_key(failing))
    assert _say(ready, sid, content="정리").status_code == 200
    assert _say(ready, sid, content="A에게", target=a["id"]).status_code == 200
    fake_gemini.parse_fail.clear()
    r = ready.post(_api(sid, "/regenerate"), json={"persona_id": failing["id"]})
    assert r.status_code == 200

    assert len(seen) == 2 + 4 * len(personas) + len(personas) + 1 + 1
    pictured = 0
    for kw in seen:
        _assert_marks_are_attachments(kw)
        # 그림 줄마다 세 표시 가운데 정확히 하나
        lines = [x for x in kw["user"].splitlines() if x.startswith("교사(")]
        marked = [
            x
            for x in lines
            if MARK.search(x) or x.endswith((ELSEWHERE, UNSEEN))
        ]
        assert len(marked) == sum(
            bool(MARK.search(x)) + x.endswith(ELSEWHERE) + x.endswith(UNSEEN)
            for x in lines
        )
        pictured = max(pictured, len(marked))
    assert pictured == 6
    last = seen[-1]
    assert last["persona_key"] == _key(failing)
    assert last["user"].count(ELSEWHERE) == 2
    assert last["user"].count(UNSEEN) == 2  # 상한 밖 1 + 파일 없음 1
    assert _labels(last) == ["[제시 그림 4]", "[제시 그림 5]"]


def test_scene_without_pictures_is_unchanged(
    ready, fake_gemini, sim_db, monkeypatch
):
    """그림 없는 장면: 모든 학생이 표시 없는 같은 대화 줄을 받는다(앞 장면에 그림이 있어도)."""
    sid, personas = _create(ready)
    assert _say(ready, sid, picture=png()).status_code == 200
    assert (
        ready.post(_api(sid, "/advance"), json={"mode": "skip"}).status_code
        == 200
    )
    assert ready.post(_api(sid, "/phases/1/enter")).status_code == 200

    seen = _spy_users(monkeypatch, fake_gemini)
    r = _say(ready, sid, content="그림 없는 발화")
    assert r.status_code == 200
    asked = r.json()["utterances"][0]["seq"]
    names = {p["id"]: p["display_name"] for p in personas}
    expected = [
        session_service._transcript_line(u, names)
        for u in _rows(sim_db, sid)
        if u.phase_idx == 1 and u.speaker_type != "system" and u.seq <= asked
    ]
    assert len(seen) == len(personas)
    for kw in seen:
        lines = kw["user"].splitlines()
        start = lines.index("[이번 장면 대화]") + 1
        assert lines[start : start + len(expected)] == expected
        assert lines[start + len(expected) :] == [session_service.TURN_NOTE]
        assert "images" not in kw
        for mark in ("(제시 그림", ELSEWHERE, UNSEEN):
            assert mark not in kw["user"]
