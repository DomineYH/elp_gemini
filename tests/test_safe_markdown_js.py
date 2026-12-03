"""Shared safe-markdown renderer: one script, tag allowlist, pinned marked."""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SAFE_MARKDOWN_JS = Path("app/static/js/safe_markdown.js")
TEMPLATES = [
    Path("app/templates/user/dashboard.html"),
    Path("app/templates/user/report_viewer.html"),
    Path("app/templates/admin/admin_report_viewer.html"),
]


def _allowed_tags() -> set[str]:
    source = SAFE_MARKDOWN_JS.read_text(encoding="utf-8")
    match = re.search(
        r"SAFE_MARKDOWN_TAGS = new Set\(\[(.*?)\]\)", source, re.S
    )
    assert match, "SAFE_MARKDOWN_TAGS allowlist not found"
    return set(re.findall(r"'([a-z0-9]+)'", match.group(1)))


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_templates_load_shared_renderer(template):
    source = template.read_text(encoding="utf-8")

    assert '<script src="/static/js/safe_markdown.js"></script>' in source
    assert "function renderSafeMarkdown(" not in source
    assert "function sanitizeRenderedMarkdown(" not in source


def test_allowlist_keeps_markdown_tags_and_drops_active_content():
    tags = _allowed_tags()

    assert {"blockquote", "br", "p", "a", "img", "input"} <= tags
    for dangerous in (
        "script",
        "iframe",
        "object",
        "embed",
        "svg",
        "math",
        "form",
        "style",
        "link",
        "meta",
        "base",
    ):
        assert dangerous not in tags


def test_sanitizer_removes_disallowed_tags_and_limits_inputs():
    source = SAFE_MARKDOWN_JS.read_text(encoding="utf-8")

    assert "SAFE_MARKDOWN_TAGS.has(" in source
    assert "element.remove()" in source
    assert "'checkbox'" in source


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_templates_pin_marked_version(template):
    source = template.read_text(encoding="utf-8")

    assert re.search(r"cdn\.jsdelivr\.net/npm/marked@\d+\.\d+\.\d+/", source)
    assert "npm/marked/marked.min.js" not in source


def _cjk_strong_extension_js() -> str:
    source = SAFE_MARKDOWN_JS.read_text(encoding="utf-8")
    m = re.search(r"const CJK_STRONG_EXTENSION = \{.*?\n\};", source, re.S)
    assert m, "CJK_STRONG_EXTENSION not found"
    return m.group(0)


def _tokenize(src: str):
    script = (
        _cjk_strong_extension_js()
        + "\nconst lexer = { inlineTokens: s => [{ type: 'text', raw: s }] };"
        + "\nconst token = CJK_STRONG_EXTENSION.tokenizer.call("
        + f"{{ lexer }}, {json.dumps(src)});"
        + "\nconsole.log(JSON.stringify(token || null));"
    )
    res = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True
    )
    return json.loads(res.stdout)


node_only = pytest.mark.skipif(shutil.which("node") is None, reason="node 필요")


def test_cjk_strong_extension_registered_once():
    source = SAFE_MARKDOWN_JS.read_text(encoding="utf-8")

    assert source.count("marked.use(") == 1
    assert "marked.use({ extensions: [CJK_STRONG_EXTENSION] })" in source


@node_only
@pytest.mark.parametrize(
    ("src", "inner"),
    [
        ("**[5. 평가 계획]**을 보면", "[5. 평가 계획]"),
        ("**‘관찰’**로만", "‘관찰’"),
        ("**「제목」**은", "「제목」"),
        ("**강조**를", "강조"),
        ("**굵게 *기울임* 포함**이다", "굵게 *기울임* 포함"),
        ("**`npm install`**을", "`npm install`"),
    ],
)
def test_cjk_strong_tokenizes_bold_followed_by_josa(src, inner):
    token = _tokenize(src)

    assert token["type"] == "strong"
    assert token["raw"] == f"**{inner}**"
    assert token["text"] == inner
    # Nested inline markup (e.g. *기울임*) is left to marked's lexer.
    assert token["tokens"] == [{"type": "text", "raw": inner}]


@node_only
@pytest.mark.parametrize(
    "src",
    [
        "`**코드**을`",
        "```\n**코드**을\n```",
        "** b ** c",
        "**\n줄바꿈**을",
        "__밑줄__",
        "**x `y**` z",
    ],
)
def test_cjk_strong_leaves_other_markup_alone(src):
    assert _tokenize(src) is None


@node_only
def test_cjk_strong_start_points_at_first_double_star():
    script = (
        _cjk_strong_extension_js()
        + "\nconsole.log(JSON.stringify(["
        + "CJK_STRONG_EXTENSION.start('현재 **x**'),"
        + "CJK_STRONG_EXTENSION.start('없음')]));"
    )
    res = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True
    )
    assert json.loads(res.stdout) == [3, -1]


# marked 15.0.12 의 npm 배포본 그대로다. 화면은 CDN 의 같은 판을 쓴다 (#528)
MARKED_JS = Path("tests/js/vendor/marked.min.js")

REFERENCE_NAMES = [
    "1_초등정보교육과정.pdf",
    "[x] 정보과 평가기준.pdf",
    "[ ] 정보과 평가기준.pdf",
    "a  b.pdf",
    "*굵게*.pdf",
    "**굵게**.pdf",
    "_초안_ 최종.pdf",
    "`코드`.pdf",
    "<b>x</b>.pdf",
    "<script>x</script>.pdf",
    "# 제목.pdf",
    "1. 목록.pdf",
    "- 대시.pdf",
    "> 인용.pdf",
    "\\역슬래시.pdf",
    "a\\*b.pdf",
    "~~취소~~.pdf",
    "&amp; R&D.pdf",
    "a|b.pdf",
    "[링크](http://e.com).pdf",
    "![그림](x.png).pdf",
    "www.example.com 자료.pdf",
    "http://a.b/c.pdf",
    "a@b.com.pdf",
    "    들여쓰기.pdf",
    "\U0001f4da 자료 \u2705.pdf",
    "a_b_c.pdf",
    "가_나_다.pdf",
    "2026_지도안_(최종).pdf",
    "1) 목록.pdf",
    "+ 더하기.pdf",
    "=== 줄.pdf",
    "a\tb.pdf",
    "지도안 v1.2 - 최종 (3).pdf",
    # 트리아지의 34개 밖에서 찾은 것
    "xwww.a.com",
    "WWW.A.COM",
    "\t탭.pdf",
    "1.평가기준.pdf",
    "**‘관찰’**로.pdf",
]


def _marked_html(docs: list[str]) -> list[str]:
    # 브라우저처럼 전역 스크립트로 읽는다. require 는 가까운 package.json 에 좌우된다.
    setup = (
        _cjk_strong_extension_js()
        + "\nmarked.use({ extensions: [CJK_STRONG_EXTENSION] });"
    )
    script = (
        "const vm = require('vm'), fs = require('fs');"
        "const ctx = vm.createContext({});"
        f"vm.runInContext(fs.readFileSync({json.dumps(str(MARKED_JS))},"
        " 'utf8'), ctx);"
        f"vm.runInContext({json.dumps(setup)}, ctx);"
        "const docs = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(docs.map(d => ctx.marked.parse(d))));"
    )
    res = subprocess.run(
        ["node", "-e", script],
        input=json.dumps(docs),
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(res.stdout)


def test_vendored_marked_is_the_version_templates_pin():
    head = MARKED_JS.read_text(encoding="utf-8")[:200]

    for template in TEMPLATES:
        pinned = re.search(
            r"npm/marked@(\d+\.\d+\.\d+)/", template.read_text(encoding="utf-8")
        )
        assert f"marked v{pinned.group(1)} " in head


@node_only
def test_report_reference_names_render_as_plain_list_items():
    """#528: 이름에 Markdown 문법이 있어도 목록 항목의 글자가 이름 그대로다."""
    from unittest.mock import AsyncMock, patch

    from app.services.lessonplan_analysis_service import (
        LessonPlanAnalysisService,
    )

    with patch("app.services.lessonplan_analysis_service.genai.Client"):
        service = LessonPlanAnalysisService(AsyncMock())
    raw = "## 종합 평가\n\n본문\n\n### File Search 참고 문서\n- 모델이 쓴 줄\n"
    # 이름을 평가기준 자리(첫 항목)와 지도안 자리(마지막 줄)에 한 번씩 넣는다
    cases = [([name], "수업안.pdf") for name in REFERENCE_NAMES] + [
        (["기준"], name) for name in REFERENCE_NAMES
    ]

    rendered = _marked_html(
        [
            service._post_process_report(
                raw, criteria_aliases=aliases, lessonplan_original_filename=f
            )
            for aliases, f in cases
        ]
    )

    for (aliases, filename), page in zip(cases, rendered):
        section = page.split("File Search 참고 문서</h3>", 1)[1].strip()
        listing = re.fullmatch(r"<ul>\n((?:<li>[^\n]*</li>\n)+)</ul>", section)
        assert listing, section
        items = re.findall(r"<li>(.*)</li>", listing.group(1))
        # 항목 안에 요소가 하나도 없다 (input, em, code, b, h1, ol, a ...)
        assert not [item for item in items if "<" in item], section
        assert [html.unescape(item) for item in items] == aliases + [filename]
