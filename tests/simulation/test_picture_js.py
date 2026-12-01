"""진행 화면의 제시 그림 (#509): 보이기·대기 안내·붙이기·보내기·올리기·그리기.

요청 → 렌더링이 bindInput·say·run·render 를 거치므로 test_dm_status_js.py 처럼 스크립트 블록 전체를
node 가짜 DOM에서 돌린다. 시나리오마다 node 를 한 번 띄운다.
"""

import json
import re
import shutil
import subprocess

import pytest

from tests.simulation.test_dm_status_js import TEMPLATE, _page, _seed

STYLE = TEMPLATE.with_name("_sim_style.html")
NOTICE = "제시 그림 때문에 반응을 만들지 못했을 수 있습니다."
WAIT = "그림을 보고 있어요… 조금 더 걸릴 수 있어요."

_node = pytest.mark.skipif(shutil.which("node") is None, reason="node 필요")

_JS = r"""
const PAGE = __PAGE__, SEED = __SEED__;
const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };

function makeEnv(queue) {
    const env = { calls: [], queue, intervals: new Map(), nextTimer: 1, ctx: [], captures: [], clicks: [],
        confirms: [], confirmAnswer: true, revoked: [], objectUrls: 0,
        image: { ok: true, w: 300, h: 200 }, b64: () => 100 };
    const els = {};
    const mk = (id, tag) => {
        const cls = new Set(), attrs = {};
        let text = "";
        const e = {
            id, tag, children: [], value: "", disabled: false, className: "", title: "", style: {},
            listeners: {}, onclick: null, beforeId: null, scrollTop: 0, width: 0, height: 0,
            classList: {
                add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c),
                toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)),
            },
            get textContent() { return text + e.children.map(c => c.textContent).join(""); },
            set textContent(v) { text = String(v); e.children = []; },
            setAttribute(k, v) { attrs[k] = String(v); },
            getAttribute: k => (k in attrs ? attrs[k] : null),
            removeAttribute(k) { delete attrs[k]; if (k === "src") e.src = ""; },
            append(...n) { e.children.push(...n.map(wrap)); },
            prepend(...n) { e.children.unshift(...n.map(wrap)); },
            replaceChildren(...n) { text = ""; e.children = n.map(wrap); },
            before(node) { node.beforeId = e.id; },
            get nextElementSibling() { return e.beforeId ? els[e.beforeId] : null; },
            addEventListener(t, f) { (e.listeners[t] ??= []).push(f); },
            // preventDefault 가 불렸는지 돌려준다
            dispatch(t, ev = {}) {
                let prevented = false;
                (e.listeners[t] || []).forEach(f => f({ preventDefault() { prevented = true; }, stopPropagation() {}, target: e, ...ev }));
                return prevented;
            },
            requestSubmit() { e.dispatch("submit"); },
            focus() { if (!e.disabled) document.activeElement = e; },
            blur() { document.activeElement = document.body; },
            contains: x => !!x && ["dmInput", "dmSubmit", "dmClose"].includes(x.id),
            querySelector: () => els.dmSubmit,
            click() { env.clicks.push(e.id); e.dispatch("click"); },
            getContext() {
                const who = e.id || e.tag;
                return new Proxy({}, {
                    get: (_, k) => (...a) => { env.ctx.push([who, k, ...a]); },
                    set: (_, k, v) => { env.ctx.push([who, k + "=", v]); return true; },
                });
            },
            toDataURL(type = "image/png", q) {
                env.ctx.push([e.id || e.tag, "toDataURL", type, q]);
                return "data:" + type + ";base64," + "A".repeat(env.b64(type, q));
            },
            getBoundingClientRect: () => ({ left: 10, top: 20, width: 384, height: 288 }),
            setPointerCapture(pid) { env.captures.push(pid); },
        };
        return e;
    };
    const wrap = n => (typeof n === "string" ? { textContent: n, children: [], className: "" } : n);
    for (const [id, s] of Object.entries(SEED)) {
        els[id] = mk(id);
        if (s.hidden) els[id].classList.add("hidden");
        els[id].disabled = s.disabled;
        if (s.text) els[id].textContent = s.text;
        if (s.width) Object.assign(els[id], { width: s.width, height: s.height });
    }
    els.dmSubmit = mk("dmSubmit");
    els.retryBox.beforeId = "tForm";
    els.dmModal.firstElementChild = { scrollTop: 0, scrollHeight: 300 };
    const document = {
        body: { id: "body" }, activeElement: null, listeners: {},
        getElementById: id => els[id] || null,
        createElement: tag => mk("", tag),
        addEventListener(t, f) { (document.listeners[t] ??= []).push(f); },
    };
    document.activeElement = document.body;
    env.$ = id => els[id];
    env.document = document;
    env.key = (k, extra = {}) => document.listeners.keydown.forEach(f => f({ key: k, preventDefault() {}, ...extra }));
    env.fetch = (url, init) => {
        env.calls.push({ method: init.method, url, body: init.body ? JSON.parse(init.body) : undefined });
        const next = env.queue.shift();
        if (!next) throw new Error("대역에 준비되지 않은 요청: " + init.method + " " + url);
        return next();
    };
    env.setInterval = fn => { const id = env.nextTimer++; env.intervals.set(id, fn); return id; };
    env.clearInterval = id => env.intervals.delete(id);
    class Image {
        // env.held 가 배열이면 풀기를 붙잡아 두고, 테스트가 그 함수를 불러 끝낸다
        async decode() {
            if (env.held) await new Promise(r => env.held.push(r));
            if (!env.image.ok) return Promise.reject(new Error("decode"));
            this.naturalWidth = env.image.w; this.naturalHeight = env.image.h;
            return Promise.resolve();
        }
    }
    const URL = {
        createObjectURL: () => "blob:" + ++env.objectUrls,
        revokeObjectURL: u => env.revoked.push(u),
    };
    new Function("document", "fetch", "matchMedia", "setInterval", "clearInterval", "setTimeout", "confirm", "window",
        "Image", "URL", PAGE)(
        document, env.fetch, () => ({ matches: false }), env.setInterval, env.clearInterval,
        fn => fn(), m => { env.confirms.push(m); return env.confirmAnswer; }, { location: {} }, Image, URL);
    return env;
}

const resp = (status, body, headers = {}) => () => Promise.resolve({
    ok: status >= 200 && status < 300, status,
    headers: { get: k => headers[k] ?? null },
    json: async () => body,
});
const err = (status, code, message, headers) => resp(status, { detail: { code, message } }, headers);
const deferred = () => { let go; const p = new Promise(r => (go = r)); const f = () => p; f.settle = r => go(r()); return f; };

const AGREE = { agreed_persona_ids: [], pledged_persona_ids: [], understanding: { 1: 40, 2: 55 }, count: 0, total: 2, all_agreed: false };
const T = (id, target, extra = {}) => ({ id, seq: id, phase_idx: 0, speaker_type: "teacher", target_persona_id: target,
    content: "발문" + id, structured: { source: "user" }, ...extra });
const S = (id, persona, extra = {}) => ({ id, seq: id, phase_idx: 0, speaker_type: "student", persona_id: persona,
    content: "네", structured: { utterance: "네" }, failed: false, ...extra });
function state(extra = []) {
    return {
        session: { status: "running", current_phase_idx: 0, teacher_turns_used: 1 },
        phases: [{ idx: 0, name: "도입", teacher_prompt: "발문" }, { idx: 1, name: "전개", teacher_prompt: "발문2" }],
        personas: [1, 2].map(id => ({ id, display_name: id === 1 ? "채원" : "지호", color_key: "p" + id,
            adapted_level: "부분 도달", adapted_profile: { behavior_summary: "" } })),
        utterances: [T(1, null), S(2, 1), S(3, 2), ...extra],
        agreement: AGREE,
    };
}
const turn = (target, extra = {}) => resp(200, {
    utterances: [T(10, target), S(11, target ?? 1)],
    agreement: AGREE, teacher_turns_used: 2, failed_persona_ids: [], ...extra,
});

async function boot(st = state()) {
    const env = makeEnv([resp(200, st)]);
    await flush();
    return env;
}
const openSeat = (env, i = 0) => env.$("seats").children[i].dispatch("click");
async function submit(env, key, text, ...answers) {
    env.queue.push(...answers);
    env.$(key + "Input").value = text;
    env.$(key + "Form").dispatch("submit");
    await flush();
}
async function upload(env, key = "t", file = { type: "image/png" }) {
    const input = env.$(key + "File");
    input.files = [file];
    input.value = "C:\\fakepath\\a.png";
    input.dispatch("change");
    await flush();
}
const bodies = env => env.calls.filter(c => c.method === "POST").map(c => c.body);
const pic = (env, key) => ({ shown: !env.$(key + "Pic").classList.contains("hidden"), src: env.$(key + "PicImg").src || "" });
const find = (n, pred, acc = []) => { if (pred(n)) acc.push(n); (n.children || []).forEach(c => find(c, pred, acc)); return acc; };
const imgs = n => find(n, x => x.tag === "img");
const imgInfo = n => imgs(n).map(x => ({ alt: x.alt, src: x.src, loading: x.loading, cls: x.className }));
// 대기 말풍선마다 [자식 수, 안내 글, aria-label]
const typings = n => find(n, x => /\btyping\b/.test(x.className || "")).map(x =>
    [x.children.length, x.children.length > 3 ? x.children[3].textContent : "", x.getAttribute("aria-label")]);
const seat = (env, i) => env.$("seats").children[i];

(async () => {
    const out = {};
__BODY__
    console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


def _seed_with_size(html: str) -> dict:
    seed = _seed(html)
    for m in re.finditer(r'<canvas\s[^>]*\bid="(\w+)"[^>]*>', html):
        size = dict(re.findall(r'\b(width|height)="(\d+)"', m.group(0)))
        seed[m.group(1)].update({k: int(v) for k, v in size.items()})
    return seed


def _run(body: str) -> dict:
    html, page = _page()
    js = (
        _JS.replace("__PAGE__", json.dumps(page))
        .replace("__SEED__", json.dumps(_seed_with_size(html)))
        .replace("__BODY__", body)
    )
    res = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr[-3000:]
    return json.loads(res.stdout)


# ---------- 보이기와 대기 안내 (단위 1) ----------


@_node
def test_teacher_picture_img_in_seat_top_and_dm():
    out = _run(
        r"""
    const env = await boot(state([T(4, null, { content: "<b>x</b>", picture_url: "/pic/4" }),
        T(5, 1, { picture_url: "/pic/5" }), T(6, 2)]));
    openSeat(env, 0);
    out.seat0 = imgInfo(seat(env, 0)); out.seat1 = imgInfo(seat(env, 1));
    out.top = imgInfo(env.$("teacherLast")); out.topText = env.$("teacherLast").textContent;
    out.dm = imgInfo(env.$("dmFeed"));
    out.innerHTML = find(env.$("seats"), n => "innerHTML" in n).length + find(env.$("dmFeed"), n => "innerHTML" in n).length;
    """
    )
    img = {"alt": "제시 그림", "loading": "lazy", "cls": "pic"}
    assert out["seat0"] == [{**img, "src": "/pic/4"}, {**img, "src": "/pic/5"}]
    assert out["seat1"] == [{**img, "src": "/pic/4"}]
    assert out["top"] == [{**img, "src": "/pic/4"}]
    assert out["dm"] == [{**img, "src": "/pic/4"}, {**img, "src": "/pic/5"}]
    assert out["topText"] == "<b>x</b>" and out["innerHTML"] == 0


@_node
def test_picture_node_reused_across_renders():
    out = _run(
        r"""
    const env = await boot(state([T(4, null, { picture_url: "/pic/4" })]));
    const a = [imgs(seat(env, 0))[0], imgs(env.$("teacherLast"))[0]];
    openSeat(env, 0);
    const b = [imgs(seat(env, 0))[0], imgs(env.$("teacherLast"))[0]];
    const dm1 = imgs(env.$("dmFeed"))[0];
    env.$("dmClose").dispatch("click"); openSeat(env, 0);
    out.same = [a[0] === b[0], a[1] === b[1], dm1 === imgs(env.$("dmFeed"))[0]];
    out.distinct = a[0] !== a[1] && a[0] !== dm1;
    """
    )
    assert out["same"] == [True, True, True] and out["distinct"]


@_node
@pytest.mark.parametrize(
    "extra,expect",
    [
        ('T(4, null, { picture_url: "/p" })', [True, True]),
        ('T(4, 1, { picture_url: "/p" })', [True, False]),
        ('T(4, null, { phase_idx: 1, picture_url: "/p" })', [False, False]),
        ("T(4, null)", [False, False]),
    ],
    ids=["class", "dm_to_1", "other_phase", "none"],
)
def test_waiting_notice_from_earlier_pictures(extra, expect):
    out = _run(
        rf"""
    const env = await boot(state([{extra}]));
    const w = deferred();
    await submit(env, "t", "글", w);
    out.t = [typings(seat(env, 0)), typings(seat(env, 1))];
    w.settle(turn(null)); await flush();
    out.after = typings(env.$("seats"));
    """
    )
    for i, on in enumerate(expect):
        ((n, note, label),) = out["t"][i]
        name = "채원" if i == 0 else "지호"
        if on:
            assert (n, note, label) == (
                4,
                WAIT,
                f"{name} 반응 생성 중 · 그림을 보고 있어요",
            )
        else:
            assert (n, note, label) == (3, "", f"{name} 반응 생성 중")
    assert out["after"] == []


@_node
def test_waiting_notice_on_regenerate():
    out = _run(
        r"""
    const env = await boot(state([T(4, null, { picture_url: "/p" }), S(5, 1, { failed: true })]));
    const btn = find(seat(env, 0), n => n.textContent === "다시 생성" && n.tag === "button")[0];
    const w = deferred(); env.queue.push(w);
    btn.dispatch("click"); await flush();
    out.t = [typings(seat(env, 0)), typings(seat(env, 1))];
    out.url = env.calls[env.calls.length - 1].url.split("/").pop();
    """
    )
    assert out["url"] == "regenerate"
    assert out["t"][0][0][:2] == [4, WAIT] and out["t"][1] == []


@_node
def test_picture_notice_shown_as_status():
    out = _run(
        rf"""
    let env = await boot();
    await submit(env, "t", "글", turn(null, {{ picture_notice: {json.dumps(NOTICE)} }}));
    out.with = env.$("simStatus").textContent;
    env = await boot();
    await submit(env, "t", "글", turn(null));
    out.without = env.$("simStatus").textContent;
    """
    )
    assert out == {"with": NOTICE, "without": ""}


# ---------- 붙이기·보내기·파일 올리기 (단위 2) ----------

A100 = "A" * 100
JPEG = "data:image/jpeg;base64," + A100
UNREADABLE_FILE = (
    "이 파일은 그림으로 열 수 없습니다. PNG·JPEG·WebP 파일을 올려 주세요."
)
TOO_BIG = "그림을 1MB 아래로 줄이지 못했습니다. 다른 그림을 올려 주세요."


@_node
def test_say_body_has_picture_only_when_attached():
    out = _run(
        r"""
    const env = await boot();
    await upload(env);
    await submit(env, "t", "글", turn(null));
    await submit(env, "t", "다음 글", turn(null));
    out.bodies = bodies(env);
    out.keys = out.bodies.map(b => Object.keys(b).sort());
    """
    )
    assert out["bodies"][0]["picture"] == A100
    assert out["keys"] == [
        ["content", "phase_idx", "picture", "target_persona_id"],
        ["content", "phase_idx", "target_persona_id"],
    ]


@_node
def test_attachment_leaves_form_on_send():
    out = _run(
        r"""
    const env = await boot();
    await upload(env);
    out.before = pic(env, "t");
    const w = deferred();
    await submit(env, "t", "글", w);
    out.during = pic(env, "t");
    await submit(env, "t", "두 번째");
    w.settle(turn(null)); await flush();
    out.after = pic(env, "t");
    out.posts = bodies(env).length;
    """
    )
    assert out["before"] == {"shown": True, "src": JPEG}
    assert out["during"] == out["after"] == {"shown": False, "src": ""}
    assert out["posts"] == 1


@_node
def test_503_retry_resends_text_and_picture():
    out = _run(
        r"""
    const env = await boot();
    await upload(env);
    await submit(env, "t", "글", err(503, "MODEL_OVERLOADED", "혼잡", { "Retry-After": "0" }));
    out.input = env.$("tInput").value; out.pic = pic(env, "t");
    out.box = !env.$("retryBox").classList.contains("hidden");
    env.queue.push(turn(null));
    env.$("retryBtn").onclick(); await flush();
    const b = bodies(env);
    out.same = b.length === 2 && JSON.stringify(b[0]) === JSON.stringify(b[1]);
    out.picture = b[1].picture;
    """
    )
    assert out["input"] == "" and out["pic"] == {"shown": False, "src": ""}
    assert out["box"] and out["same"] and out["picture"] == A100


@_node
@pytest.mark.parametrize(
    "code", ["PICTURE_INVALID", "PICTURE_BLOCKED", "PICTURE_UNREADABLE"]
)
def test_422_picture_codes_restore_text_and_picture(code):
    out = _run(
        rf"""
    const env = await boot();
    await upload(env);
    await submit(env, "t", "글", err(422, "{code}", "서버 문구 {code}"));
    out.input = env.$("tInput").value; out.pic = pic(env, "t");
    out.status = env.$("simStatus").textContent;
    out.box = env.$("retryBox").classList.contains("hidden");
    """
    )
    assert out == {
        "input": "글",
        "pic": {"shown": True, "src": JPEG},
        "status": f"서버 문구 {code}",
        "box": True,
    }


@_node
def test_empty_text_blocked_even_with_picture():
    out = _run(
        r"""
    const env = await boot();
    await upload(env);
    await submit(env, "t", "   ");
    out.posts = bodies(env).length; out.status = env.$("simStatus").textContent; out.pic = pic(env, "t");
    """
    )
    assert out == {
        "posts": 0,
        "status": "내용을 입력해 주세요.",
        "pic": {"shown": True, "src": JPEG},
    }


@_node
def test_remove_clears_attachment():
    out = _run(
        r"""
    const env = await boot();
    await upload(env);
    env.$("tPicDel").dispatch("click");
    out.pic = pic(env, "t"); out.focus = env.document.activeElement.id;
    await submit(env, "t", "글", turn(null));
    out.keys = Object.keys(bodies(env)[0]).sort();
    """
    )
    assert out["pic"] == {"shown": False, "src": ""} and out["focus"] == "tUp"
    assert "picture" not in out["keys"]


@_node
@pytest.mark.parametrize(
    "w,h,size",
    [
        (4000, 3000, [768, 576]),
        (3000, 4000, [576, 768]),
        (300, 200, [300, 200]),
    ],
)
def test_upload_redrawn_within_768_as_jpeg(w, h, size):
    out = _run(
        rf"""
    const env = await boot();
    env.$("tUp").dispatch("click");
    out.clicks = env.clicks;
    env.image = {{ ok: true, w: {w}, h: {h} }};
    await upload(env, "t", {{ type: "image/webp" }});
    const c = env.ctx.filter(x => x[0] === "canvas");
    out.draw = c.filter(x => x[1] === "drawImage").map(x => x.slice(3));
    out.fill = c.filter(x => ["fillStyle=", "fillRect"].includes(x[1])).map(x => x.slice(1));
    out.enc = c.filter(x => x[1] === "toDataURL").map(x => x.slice(2));
    out.revoked = env.revoked; out.value = env.$("tFile").value; out.pic = pic(env, "t");
    """
    )
    assert out["clicks"] == ["tFile"]
    assert out["draw"] == [[0, 0, *size]]
    assert out["fill"] == [["fillStyle=", "#fff"], ["fillRect", 0, 0, *size]]
    assert out["enc"] == [["image/jpeg", 0.85]]
    assert out["revoked"] == ["blob:1"] and out["value"] == ""
    assert out["pic"] == {"shown": True, "src": JPEG}


@_node
def test_upload_bad_file_attaches_nothing():
    out = _run(
        r"""
    let env = await boot();
    env.image.ok = false;
    await upload(env);
    out.bad = [env.$("simStatus").textContent, pic(env, "t").shown, env.revoked];
    env = await boot();
    await upload(env, "t", { type: "image/gif" });
    out.gif = [env.$("simStatus").textContent, pic(env, "t").shown, env.objectUrls];
    """
    )
    assert out["bad"] == [UNREADABLE_FILE, False, ["blob:1"]]
    assert out["gif"] == [UNREADABLE_FILE, False, 0]


@_node
def test_over_limit_reencodes_then_gives_up():
    out = _run(
        r"""
    let env = await boot();
    env.b64 = (t, q) => (q === 0.85 ? 1398101 : 1398100);
    await upload(env);
    out.retry = [env.ctx.filter(x => x[1] === "toDataURL").map(x => x.slice(2)), pic(env, "t").src.length];
    env = await boot();
    env.b64 = () => 1398101;
    await upload(env);
    out.fail = [env.$("simStatus").textContent, pic(env, "t").shown];
    """
    )
    assert out["retry"] == [
        [["image/jpeg", 0.85], ["image/jpeg", 0.6]],
        len("data:image/jpeg;base64,") + 1398100,
    ]
    assert out["fail"] == [TOO_BIG, False]


@_node
def test_picture_buttons_follow_say_state():
    out = _run(
        r"""
    const ids = ["tDraw", "tUp", "dmDraw", "dmUp"];
    const env = await boot();
    out.idle = ids.map(id => env.$(id).disabled);
    const w = deferred();
    await submit(env, "t", "글", w);
    out.busy = ids.map(id => env.$(id).disabled);
    w.settle(turn(null)); await flush();
    out.done = ids.map(id => env.$(id).disabled);
    """
    )
    assert out == {"idle": [False] * 4, "busy": [True] * 4, "done": [False] * 4}


@_node
def test_waiting_notice_for_outgoing_picture():
    out = _run(
        r"""
    let env = await boot();
    await upload(env);
    let w = deferred();
    await submit(env, "t", "글", w);
    out.class = [typings(seat(env, 0)), typings(seat(env, 1))].map(t => t[0][1]);

    env = await boot();
    openSeat(env, 0);
    await upload(env, "dm");
    w = deferred();
    await submit(env, "dm", "글", w);
    out.dm = [typings(seat(env, 0)), typings(seat(env, 1)), typings(env.$("dmFeed"))];

    env = await boot();
    await upload(env);
    await submit(env, "t", "글", err(503, "MODEL_OVERLOADED", "혼잡", { "Retry-After": "0" }));
    w = deferred(); env.queue.push(w);
    env.$("retryBtn").onclick(); await flush();
    out.retry = [typings(seat(env, 0)), typings(seat(env, 1))].map(t => t[0][1]);
    """
    )
    assert out["class"] == [WAIT, WAIT]
    seat0, seat1, dm = out["dm"]
    assert seat0[0][1] == WAIT and seat1 == [] and dm[0][1] == WAIT
    assert out["retry"] == [WAIT, WAIT]


@_node
def test_main_and_dm_attachments_are_separate():
    out = _run(
        r"""
    const env = await boot();
    openSeat(env, 0);
    await upload(env, "dm");
    out.open = [pic(env, "dm").shown, pic(env, "t").shown];
    await submit(env, "dm", "1:1 글", turn(1));
    env.$("dmClose").dispatch("click");
    await submit(env, "t", "전체 글", turn(null));
    out.bodies = bodies(env).map(b => [b.target_persona_id, "picture" in b]);
    """
    )
    assert out["open"] == [True, False]
    assert out["bodies"] == [[1, True], [None, False]]


@_node
def test_restored_dm_picture_dropped_for_other_student():
    out = _run(
        r"""
    const env = await boot();
    openSeat(env, 0);
    await upload(env, "dm");
    await submit(env, "dm", "글", err(422, "PICTURE_BLOCKED", "막힘"));
    out.restored = [env.$("dmInput").value, pic(env, "dm").shown];
    env.$("dmClose").dispatch("click");
    openSeat(env, 1);
    out.other = [env.$("dmInput").value, pic(env, "dm")];
    """
    )
    assert out["restored"] == ["글", True]
    assert out["other"] == ["", {"shown": False, "src": ""}]


@_node
def test_dm_422_restores_inside_window():
    out = _run(
        r"""
    const env = await boot();
    openSeat(env, 0);
    await upload(env, "dm");
    await submit(env, "dm", "글", err(422, "PICTURE_INVALID", "형식"));
    out.s = [env.$("dmTurnNote").textContent, env.$("simStatus").textContent, env.$("dmInput").value, pic(env, "dm")];
    """
    )
    assert out["s"] == ["형식", "", "글", {"shown": True, "src": JPEG}]


PREPARING = "그림을 준비하고 있어요. 잠시 뒤 다시 보내 주세요."


@_node
def test_submit_waits_for_picture_being_prepared():
    out = _run(
        r"""
    const env = await boot();
    env.held = [];
    await upload(env);
    await submit(env, "t", "글");
    env.$("tInput").dispatch("keydown", { key: "Enter" });
    out.blocked = [bodies(env).length, env.$("simStatus").textContent, env.$("tInput").value, pic(env, "t")];
    env.held.shift()(); await flush();
    out.ready = [pic(env, "t").src, env.$("simStatus").textContent];
    await submit(env, "t", "글", turn(null));
    await submit(env, "t", "다음 글", turn(null));
    out.pictures = bodies(env).map(b => b.picture);
    """
    )
    assert out["blocked"] == [0, PREPARING, "글", {"shown": True, "src": ""}]
    assert out["ready"] == [JPEG, ""]
    assert out["pictures"] == [A100, None]


@_node
def test_only_latest_picked_file_attaches():
    out = _run(
        r"""
    const env = await boot();
    env.held = [];
    await upload(env);
    await upload(env);
    env.b64 = () => 7; env.held[1](); await flush();
    out.b = pic(env, "t").src;
    env.b64 = () => 9; env.held[0](); await flush();
    out.after = pic(env, "t").src;
    out.revoked = env.revoked.sort();
    """
    )
    seven = "data:image/jpeg;base64," + "A" * 7
    assert out["b"] == out["after"] == seven
    assert out["revoked"] == ["blob:1", "blob:2"]


@_node
def test_remove_during_prepare_cancels_it():
    out = _run(
        r"""
    const env = await boot();
    env.held = [];
    await upload(env);
    env.$("tPicDel").dispatch("click");
    env.held.shift()(); await flush();
    out.pic = pic(env, "t");
    await submit(env, "t", "글", turn(null));
    out.keys = bodies(env).map(b => "picture" in b);
    """
    )
    assert out["pic"] == {"shown": False, "src": ""}
    assert out["keys"] == [False]


@_node
@pytest.mark.parametrize("key", ["t", "dm"])
def test_remove_reachable_while_first_file_prepares(key):
    out = _run(
        r"""
    const env = await boot();
    const key = "__KEY__";
    if (key === "dm") openSeat(env, 0);
    env.held = [];
    await upload(env, key);
    const thumb = () => !env.$(key + "PicImg").classList.contains("hidden");
    // 1:1 창이 열려 있으면 안내는 창 안 줄에 뜬다
    const status = () => env.$("simStatus").textContent + env.$("dmTurnNote").textContent;
    out.during = [pic(env, key), thumb()];
    await submit(env, key, "글");
    out.notice = status();
    env.$(key + "PicDel").dispatch("click");
    out.cancelled = [pic(env, key).shown, status()];
    env.held.shift()(); await flush();
    out.after = [pic(env, key), thumb(), status(), bodies(env).length];
    """.replace(
            "__KEY__", key
        )
    )
    assert out["during"] == [{"shown": True, "src": ""}, False]
    assert out["notice"] == PREPARING
    assert out["cancelled"] == [False, ""]
    assert out["after"] == [{"shown": False, "src": ""}, False, "", 0]


@_node
def test_failed_first_file_hides_remove_again():
    out = _run(
        r"""
    const env = await boot();
    env.held = [];
    env.image.ok = false;
    await upload(env);
    out.during = pic(env, "t").shown;
    env.held.shift()(); await flush();
    out.after = pic(env, "t").shown;
    """
    )
    assert out == {"during": True, "after": False}


@_node
def test_draw_attach_clears_preparing_notice():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    env.held = [];
    await upload(env);
    await submit(env, "t", "글");
    out.notice = env.$("simStatus").textContent;
    env.$("tDraw").dispatch("click");
    line(env);
    env.$("drawOk").dispatch("click");
    out.status = env.$("simStatus").textContent;
    env.held.shift()(); await flush();
    out.after = [pic(env, "t").src.slice(0, 22), env.$("simStatus").textContent];
    """
    )
    assert out["notice"] == PREPARING
    assert out["status"] == ""
    assert out["after"] == ["data:image/png;base64,", ""]


@_node
def test_restored_dm_picture_dropped_for_other_student_after_text_edit():
    out = _run(
        r"""
    const env = await boot();
    openSeat(env, 0);
    await upload(env, "dm");
    await submit(env, "dm", "글", err(422, "PICTURE_BLOCKED", "막힘"));
    env.$("dmInput").value = "글 고침";
    env.$("dmInput").dispatch("input");
    env.$("dmClose").dispatch("click");
    openSeat(env, 1);
    out.other = [env.$("dmInput").value, pic(env, "dm")];
    await submit(env, "dm", "지호에게", turn(2));
    out.last = bodies(env).slice(1).map(b => [b.target_persona_id, "picture" in b]);
    """
    )
    assert out["other"] == ["글 고침", {"shown": False, "src": ""}]
    assert out["last"] == [[2, False]]


def _form(html: str, fid: str) -> str:
    m = re.search(rf'<form id="{fid}".*?</form>', html, re.S)
    assert m, fid
    return m.group(0)


def test_markup_names_and_notice():
    html = TEMPLATE.read_text(encoding="utf-8")
    for fid, k in [("tForm", "t"), ("dmForm", "dm")]:
        form = _form(html, fid)
        for text in [
            ">그림 그리기<",
            ">파일 올리기<",
            ">그림 떼기<",
            ">실제 학생의 얼굴·이름이 보이는 사진은 올리지 마세요<",
            f'id="{k}File" accept="image/png,image/jpeg,image/webp"',
            f'aria-describedby="{k}PicNote"',
            f'id="{k}PicNote"',
            'alt="붙인 제시 그림"',
        ]:
            assert form.count(text) == 1, (fid, text)


# ---------- 그리기 창 (단위 3) ----------

_DRAW = r"""
const pe = (env, type, x, y, extra = {}) => env.$("drawCanvas").dispatch(type,
    { clientX: x, clientY: y, pointerId: 1, pointerType: "mouse", button: 0, ...extra });
const line = (env, extra = {}) => { pe(env, "pointerdown", 50, 60, extra); pe(env, "pointermove", 90, 100, extra); pe(env, "pointerup", 90, 100, extra); };
const shown = (env, id) => !env.$(id).classList.contains("hidden");
"""


@_node
def test_draw_touch_stroke_uses_bitmap_coordinates():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    env.$("tDraw").dispatch("click");
    env.ctx = [];
    const t = { pointerType: "touch", pointerId: 7 };
    out.prevented = pe(env, "pointerdown", 110, 120, t);
    pe(env, "pointermove", 210, 170, t);
    pe(env, "pointerdown", 300, 300, { pointerType: "touch", pointerId: 8 });
    pe(env, "pointermove", 300, 300, { pointerType: "touch", pointerId: 8 });
    out.captures = env.captures;
    out.path = env.ctx.filter(x => x[0] === "drawCanvas" && ["moveTo", "lineTo"].includes(x[1])).map(x => x.slice(1));
    """
    )
    assert out["prevented"] is True and out["captures"] == [7]
    assert out["path"] == [
        ["moveTo", 200, 200],
        ["lineTo", 200.01, 200],
        ["moveTo", 200, 200],
        ["lineTo", 400, 300],
    ]


@_node
def test_draw_undo_and_clear():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    env.$("tDraw").dispatch("click");
    line(env);
    env.$("drawUndo").dispatch("click");
    env.$("drawOk").dispatch("click");
    out.undone = [env.$("drawNote").textContent, shown(env, "drawModal"), pic(env, "t").shown];
    line(env);
    env.$("drawClear").dispatch("click");
    env.$("drawOk").dispatch("click");
    out.cleared = [env.$("drawNote").textContent, shown(env, "drawModal")];
    env.$("drawUndo").dispatch("click");
    env.$("drawOk").dispatch("click");
    out.restored = [shown(env, "drawModal"), pic(env, "t").shown];
    """
    )
    assert out["undone"] == ["그린 내용이 없습니다.", True, False]
    assert out["cleared"] == ["그린 내용이 없습니다.", True]
    assert out["restored"] == [False, True]


@_node
def test_draw_attach_closes_and_returns_focus():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    env.$("tDraw").dispatch("click");
    out.opened = [shown(env, "drawModal"), env.document.activeElement.id];
    env.$("drawRed").dispatch("click");
    env.ctx = [];
    line(env);
    out.color = env.ctx.filter(x => x[1] === "strokeStyle=").map(x => x[2])[0];
    out.pressed = ["drawBlack", "drawRed"].map(id => env.$(id).getAttribute("aria-pressed"));
    env.$("drawOk").dispatch("click");
    out.closed = [shown(env, "drawModal"), env.document.activeElement.id, pic(env, "t").src.slice(0, 22), pic(env, "dm").shown];
    await submit(env, "t", "글", turn(null));
    out.picture = bodies(env)[0].picture;
    """
    )
    assert out["opened"] == [True, "drawBlack"]
    assert out["color"] == "#dc2626" and out["pressed"] == ["false", "true"]
    assert out["closed"] == [False, "tDraw", "data:image/png;base64,", False]
    assert out["picture"] == A100


@_node
def test_draw_over_limit_reencodes_then_gives_up():
    out = _run(
        _DRAW
        + r"""
    let env = await boot();
    env.b64 = (t, q) => (t === "image/png" ? 1398101 : 100);
    env.$("tDraw").dispatch("click"); line(env);
    env.$("drawOk").dispatch("click");
    out.retry = [env.ctx.filter(x => x[1] === "toDataURL").map(x => x.slice(2)), pic(env, "t").src.slice(0, 23)];
    env = await boot();
    env.b64 = () => 1398101;
    env.$("tDraw").dispatch("click"); line(env);
    env.$("drawOk").dispatch("click");
    out.fail = [env.$("drawNote").textContent, shown(env, "drawModal"), pic(env, "t").shown];
    """
    )
    assert out["retry"] == [
        [["image/png", 0.85], ["image/jpeg", 0.6]],
        "data:image/jpeg;base64,",
    ]
    assert out["fail"] == [
        "그림을 1MB 아래로 줄이지 못했습니다. 조금 지우고 다시 해 주세요.",
        True,
        False,
    ]


@_node
def test_escape_closes_only_draw_dialog():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    openSeat(env, 0);
    env.$("dmDraw").dispatch("click");
    line(env);
    env.confirmAnswer = false;
    env.key("Escape");
    out.refused = [env.confirms.length, shown(env, "drawModal"), shown(env, "dmModal")];
    env.confirmAnswer = true;
    env.key("Escape");
    out.accepted = [env.confirms, shown(env, "drawModal"), shown(env, "dmModal"), env.document.activeElement.id, pic(env, "dm").shown];
    env.$("dmDraw").dispatch("click");
    env.key("Escape");
    out.blank = [env.confirms.length, shown(env, "drawModal"), shown(env, "dmModal")];
    env.key("Escape");
    out.dm = shown(env, "dmModal");
    """
    )
    assert out["refused"] == [1, True, True]
    assert out["accepted"] == [
        ["그린 그림을 버릴까요?"] * 2,
        False,
        True,
        "dmDraw",
        False,
    ]
    assert out["blank"] == [2, False, True]
    assert out["dm"] is False


@_node
def test_draw_dialog_tab_wraps():
    out = _run(
        _DRAW
        + r"""
    const env = await boot();
    env.$("tDraw").dispatch("click");
    const tab = shiftKey => env.$("drawModal").dispatch("keydown", { key: "Tab", shiftKey });
    env.$("drawOk").focus();
    out.fwd = [tab(false), env.document.activeElement.id];
    out.back = [tab(true), env.document.activeElement.id];
    env.$("drawUndo").focus();
    out.middle = [tab(false), env.document.activeElement.id];
    """
    )
    assert out == {
        "fwd": [True, "drawClose"],
        "back": [True, "drawOk"],
        "middle": [False, "drawUndo"],
    }


def test_draw_dialog_markup():
    html = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(r'<div id="drawModal".*?\n</div>\n', html, re.S)
    assert m and "{% endblock %}" in html[m.end() :][:20]
    dialog = m.group(0)
    for text in [
        'role="dialog" aria-modal="true" aria-labelledby="drawTitle"',
        'id="drawTitle" class="font-semibold text-sm">그림 그리기<',
        'id="drawClose" class="text-gray-500 hover:text-gray-800 p-1" aria-label="닫기"',
        'role="group" aria-label="그리기 도구"',
        'id="drawCanvas" class="draw-canvas" width="768" height="576" aria-label=',
        ">검정 펜</button>",
        ">빨강 펜</button>",
        ">파랑 펜</button>",
        ">지우개</button>",
        ">되돌리기</button>",
        ">전체 지우기</button>",
        ">취소</button>",
        ">그림 붙이기</button>",
        "'파일 올리기'로 그림 파일을 붙일 수 있습니다",
    ]:
        assert dialog.count(text) == 1, text
    css = STYLE.read_text(encoding="utf-8")
    rule = re.search(r"\.draw-canvas\{([^}]*)\}", css)
    assert rule and "touch-action:none" in rule.group(1)
