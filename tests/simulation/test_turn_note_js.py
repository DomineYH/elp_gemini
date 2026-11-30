"""1:1 창 안의 안내 줄과 1:1 '말하기' 버튼의 꺼진 모양 (#408). 발화 횟수는 버튼을 끄지 않는다 (#495)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path("app/templates/user/simulation.html")
CSS = Path("app/static/css/tailwind.css")

_node = pytest.mark.skipif(shutil.which("node") is None, reason="node 필요")

_STUBS = """
const els = {};
// 안내 줄에 글이 들어가면 대화 영역이 줄어 바닥이 내려간 것과 같다 (#408)
const dmFeed = els.dmFeed = { scrollTop: 0, scrollHeight: 2000 };
let noteText = "";
els.dmTurnNote = {
    get textContent() { return noteText; },
    set textContent(v) { if (v && !noteText) dmFeed.scrollHeight += 19; noteText = v; },
};
const mk = () => ({ textContent: "", disabled: false, className: "", focus() {} });
const $ = id => els[id] ??= mk();
const tInput = $("tInput"), dmInput = $("dmInput");
// 오류 문구 줄과 재시도 상자 옮기기 (#411)
const status = $("simStatus");
let statusText = "", retryText = "";
function placeRetry() {}
function retryElsewhere() { return false; }
const dmSubmit = mk();
const dmModal = { querySelector: () => dmSubmit, classList: { add() {}, remove() {} }, contains: () => false,
    firstElementChild: { scrollTop: 0, scrollHeight: 0 } };
var document = { activeElement: null, body: null };
function refocus() {}
function syncNextLabels() {}
function syncFinished() {}
let entered = true;
function phaseUtterances() { return entered ? [1] : []; }
let busy = false, dmPersona = null, state = null;
function snap() {
    return {
        dmTurnNote: $("dmTurnNote").textContent,
        tInput: tInput.disabled, tSend: $("tSend").disabled, hintBtn: $("hintBtn").disabled,
        dmInput: dmInput.disabled, dmSubmit: dmSubmit.disabled,
        feedTop: dmFeed.scrollTop, feedHeight: dmFeed.scrollHeight,
    };
}
"""


def _fn(name: str) -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(rf"function {name}\(\) \{{.*?\n    \}}", src, re.S)
    assert m, f"{name} 함수를 찾지 못함"
    return m.group(0)


def _run(
    status: str,
    used: int,
    busy: bool,
    dm: bool,
    then: str = "",
    entered: bool = True,
    text: str = "",
) -> dict:
    state = {
        "session": {"status": status, "teacher_turns_used": used},
        "agreement": {"all_agreed": False},
    }
    script = (
        _STUBS
        + _fn("syncControls")
        + "\n"
        + _fn("closeDM")
        + f"\nstate = {json.dumps(state)}; busy = {json.dumps(busy)};"
        + f" entered = {json.dumps(entered)}; statusText = {json.dumps(text)};"
        + f" dmPersona = {json.dumps({'id': 1} if dm else None)};\n"
        + f"syncControls();\n{then}\nconsole.log(JSON.stringify(snap()));"
    )
    res = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True
    )
    return json.loads(res.stdout)


CONTROLS = ("tInput", "tSend", "dmInput", "dmSubmit", "hintBtn")


@_node
@pytest.mark.parametrize("used", [0, 39, 40, 41, 1000])
@pytest.mark.parametrize("dm", [False, True])
def test_turn_count_never_disables_controls_or_adds_a_note(used, dm):
    out = _run("running", used, False, dm)
    assert [k for k in CONTROLS if out[k]] == []
    assert out["dmTurnNote"] == ""


@_node
@pytest.mark.parametrize(
    ("status", "busy", "entered", "off"),
    [
        # 기다리는 중·진입 전: 말하기만 꺼지고 지도안 발문 버튼은 켜져 있다
        ("running", True, True, CONTROLS[:4]),
        ("running", False, False, CONTROLS[:4]),
        ("finished", False, True, CONTROLS),
    ],
)
def test_busy_entry_and_finished_still_disable_controls(
    status, busy, entered, off
):
    out = _run(status, 40, busy, True, entered=entered)
    assert tuple(k for k in CONTROLS if out[k]) == off


def test_template_has_no_turn_limit_text():
    src = TEMPLATE.read_text(encoding="utf-8")
    for gone in ("남은 발화", "상한", "teacher_turns_max", 'id="turnNote"'):
        assert gone not in src


@_node
@pytest.mark.parametrize("text", ["", "요청을 처리하지 못했습니다."])
def test_open_window_feed_stays_at_bottom_after_note(text):
    out = _run("running", 40, False, True, text=text)
    assert out["dmTurnNote"] == text
    assert out["feedTop"] == out["feedHeight"]


@_node
@pytest.mark.parametrize(
    ("dm", "then"),
    [(False, ""), (True, "dmFeed.scrollTop = 0; closeDM();")],
    ids=["closed", "closeDM"],
)
def test_closed_window_leaves_feed_scroll_alone(dm, then):
    out = _run("running", 40, False, dm, then)
    assert out["feedTop"] == 0


def _dm_modal() -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    start = src.index('<div id="dmModal"')
    return src[start : src.index("<!-- 교사 입력 (하단 고정) -->", start)]


def test_dm_turn_note_is_status_line_before_dm_form():
    modal = _dm_modal()
    m = re.search(r'<p id="dmTurnNote"[^>]*>', modal)
    assert m, "#dmModal 안에 #dmTurnNote가 없음"
    assert 'role="status"' in m.group(0)
    assert m.start() < modal.index('<form id="dmForm"')


def test_dm_submit_classes_match_tsend():
    src = TEMPLATE.read_text(encoding="utf-8")
    dm = re.search(
        r'<button type="submit" class="([^"]*)">말하기</button>', _dm_modal()
    )
    t = re.search(r'id="tSend" disabled\s+class="([^"]*)"', src)
    assert dm and t
    assert set(dm.group(1).split()) == set(t.group(1).split())
    assert {"disabled:bg-gray-400", "disabled:cursor-not-allowed"} <= set(
        dm.group(1).split()
    )


def test_built_css_has_disabled_rules():
    css = CSS.read_text(encoding="utf-8")
    assert ".disabled\\:bg-gray-400:disabled" in css
    assert ".disabled\\:cursor-not-allowed:disabled" in css


def test_dm_feed_min_height_yields_on_short_viewport():
    m = re.search(r'<div id="dmFeed"[^>]*>', _dm_modal())
    assert m, "#dmFeed가 없음"
    # 고정 12rem이면 낮은 화면(667x375)에서 안내 줄이 더해질 때 입력줄이 잘린다
    # 재시도 상자와 두 줄 오류까지 들어가도 입력줄이 보이게 남는 높이만 요구한다 (#411)
    assert "min-h-[12rem]" not in m.group(0)
    assert (
        'style="min-height:min(12rem,max(3rem,calc(85vh - 16.5rem)))"'
        in m.group(0)
    )
    assert "flex-1" in m.group(0).split('class="')[1].split('"')[0].split()


def test_dm_turn_note_wraps_between_words():
    m = re.search(r'<p id="dmTurnNote" class="([^"]*)"', _dm_modal())
    assert m and "break-keep" in m.group(1).split()
    assert ".break-keep{word-break:keep-all}" in CSS.read_text(encoding="utf-8")
