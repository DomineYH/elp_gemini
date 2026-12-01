"""제시 그림을 대화록·피드백·관리자 로그 화면의 교사 발화 옆에 보여 준다 (#510)."""

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

TRANSCRIPT = Path("app/templates/user/simulation_transcript.html")
FEEDBACK = Path("app/templates/user/simulation_feedback.html")
ADMIN = Path("app/templates/admin/admin_simulation_logs.html")
URL = "/api/simulation/sessions/7/utterances/21/picture"
SHOWN = [["제시 그림", URL]]

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node 필요"
)

# 템플릿의 el()이 쓰는 만큼만 흉내 낸 DOM
_DOM = """
function node(tag) {
    return {
        tag, className: "", textContent: "", children: [], style: {},
        listeners: {}, parent: null,
        classList: { add() {}, remove() {}, toggle() {} },
        append(...c) {
            for (const x of c) {
                if (x && typeof x === "object") x.parent = this;
                this.children.push(x);
            }
        },
        appendChild(c) { this.append(c); return c; },
        replaceChildren(...c) { this.children = []; this.append(...c); },
        addEventListener(type, fn) { this.listeners[type] = fn; },
        replaceWith(other) {
            other.parent = this.parent;
            this.parent.children[this.parent.children.indexOf(this)] = other;
        },
    };
}
const nodes = {};
const document = {
    createElement: node,
    getElementById: id => nodes[id] ||= node("#" + id),
};
const $ = document.getElementById;
const all = n => (n.children || []).flatMap(
    c => typeof c === "object" ? [c, ...all(c)] : []);
const imgs = n => all(n).filter(c => c.tag === "img")
    .map(c => [c.alt, c.src]);
const out = x => console.log(JSON.stringify(x));
"""


def _fn(path: Path, sig: str) -> str:
    """들여쓰기를 뺀 함수 본문(사용자 화면은 IIFE 안, 관리자 화면은 최상위)."""
    src = path.read_text(encoding="utf-8")
    m = re.search(
        rf"^( *)(?:async )?function {re.escape(sig)} \{{.*?\n\1\}}",
        src,
        re.S | re.M,
    )
    assert m, f"{sig}를 {path}에서 찾지 못함"
    return textwrap.dedent(m.group(0)) + "\n"


def _node(script: str):
    res = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True
    )
    return json.loads(res.stdout)


def _u(seq, speaker="teacher", picture=None, persona=None):
    return {
        "id": 20 + seq,
        "seq": seq,
        "phase_idx": 0,
        "speaker_type": speaker,
        "persona_id": persona,
        "target_persona_id": None,
        "content": f"발화 {seq}",
        "structured": None,
        "failed": False,
        "created_at": "2026-12-01T00:00:00+00:00",
        "picture_url": picture,
    }


# seq 1 그림 있는 교사 발화, 2 학생, 3 그림 없는 교사 발화
UTTS = [_u(1, picture=URL), _u(2, "student", persona=5), _u(3)]
STATE = {
    "session": {
        "id": 7,
        "status": "finished",
        "created_at": "2026-12-01T00:00:00+00:00",
        "lessonplan_filename": "plan.pdf",
    },
    "phases": [{"idx": 0, "name": "도입"}],
    "personas": [
        {
            "id": 5,
            "display_name": "민준",
            "color_key": "p1",
            "adapted_level": "상",
            "source": "dataset",
        }
    ],
    "utterances": UTTS,
}


def _item(seq, **extra):
    item = {
        "phase_idx": 0,
        "actual": "인용",
        "suggested": "추천",
        "intent": "의도",
        "persona": "민준",
        "what_worked": "변화",
        "plan_suggestion": "반영",
        **extra,
    }
    if seq != "없음":
        item["teacher_seq"] = seq
    return item


# 그림 있는 발화, 그림 없는 발화, 번호 null, 번호 키 없음(옛 피드백), 학생 발화 번호
ITEMS = [_item(1), _item(3), _item(None), _item("없음"), _item(2)]
ENVELOPE = {
    "model_name": "m",
    "latency_ms": 1000,
    "guideline_version": None,
    "feedback": {
        "risk_scenarios": [],
        "utterance_suggestions": ITEMS,
        "progress_directions": [],
        "change_directions": [],
        "individual_supports": ITEMS[:2],
    },
}
QUOTES = [SHOWN, [], [], [], []]


def test_transcript_shows_picture_only_on_utterance_with_url():
    script = (
        _DOM
        + "const utc = at => new Date(at);\n"
        + f"const state = {json.dumps(STATE)};\n"
        + "nodes.trFilter = {value: ''};\n"
        + "".join(
            _fn(TRANSCRIPT, sig)
            for sig in (
                "el(tag, className, text)",
                "clock(at)",
                "shownArtifact(utts, u)",
                "pictureEl(url)",
                "render()",
            )
        )
        + "render();\nout($('transcript').children.map(imgs));"
    )
    assert _node(script) == [SHOWN, [], []]


def test_feedback_shows_picture_next_to_quoted_teacher_utterance():
    script = (
        _DOM
        + "function showTab() {}\n"
        + "".join(
            _fn(FEEDBACK, sig)
            for sig in (
                "el(tag, className, text)",
                "pictureEl(url)",
                "quotedPicture(utterances, s)",
                "render(envelope, phases, utterances)",
                "load()",
            )
        )
        # 실제 load() 경로: 상태 응답의 발화 목록이 render 로 넘어가야 한다 (#510)
        + "const API = '/api/simulation/sessions/7';\n"
        + "function renderReportMeta() {}\n"
        + f"const state = {json.dumps({**STATE, 'session': {**STATE['session'], 'is_latest_upload': True}})};\n"
        + f"const api = async method => method === 'POST' ? {json.dumps(ENVELOPE)} : state;\n"
        + "load().then(() =>"
        + " out([$('f1').children.map(imgs), $('f4').children.map(imgs)]));"
    )
    assert _node(script) == [QUOTES, QUOTES[:2]]


def test_admin_log_shows_picture_on_utterance_and_feedback_quotes():
    state = {**STATE, "feedback": ENVELOPE}
    script = (
        _DOM
        + "const STATUS_LABEL = {};\n"
        + f"const fetch = async () => ({{ok: true, json: async () => ({json.dumps(state)})}});\n"
        + "".join(
            _fn(ADMIN, sig)
            for sig in (
                "el(tag, className, text)",
                "pictureEl(url)",
                "quotedPicture(utterances, s)",
                "loadDetail(sid)",
                "renderFeedback(envelope, phaseNames, utterances)",
            )
        )
        + "loadDetail(7).then(() => {\n"
        + "    const [, first, , , fourth] = $('detailFeedback').children;\n"
        + "    out([$('detailUtterances').children.map(imgs),\n"
        + "        first.children.slice(1).map(imgs),\n"
        + "        fourth.children[1].children.map(imgs)]);\n"
        + "});"
    )
    assert _node(script) == [[SHOWN, [], []], QUOTES, QUOTES[:2]]


def test_missing_file_becomes_text_instead_of_broken_image():
    script = (
        _DOM
        + _fn(TRANSCRIPT, "el(tag, className, text)")
        + _fn(TRANSCRIPT, "pictureEl(url)")
        + "const li = node('li');\n"
        + f"const img = pictureEl({json.dumps(URL)});\n"
        + "li.append(img);\nimg.listeners.error();\n"
        + "out([imgs(li), li.children.map(c => c.textContent)]);"
    )
    assert _node(script) == [[], ["(제시 그림을 불러오지 못했습니다)"]]


def test_templates_share_same_helpers_and_build_no_url():
    sig = "pictureEl(url)"
    assert _fn(TRANSCRIPT, sig) == _fn(FEEDBACK, sig) == _fn(ADMIN, sig)
    sig = "quotedPicture(utterances, s)"
    assert _fn(FEEDBACK, sig) == _fn(ADMIN, sig)
    # 그림 주소는 서버가 준 picture_url 만 쓴다
    for path in (TRANSCRIPT, FEEDBACK, ADMIN):
        assert "/picture" not in path.read_text(encoding="utf-8"), path
