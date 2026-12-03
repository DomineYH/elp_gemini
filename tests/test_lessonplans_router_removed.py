"""Legacy /api/lessonplans router registration tests."""

from fastapi.testclient import TestClient

from app.main import app


def test_legacy_lessonplans_router_is_not_registered():
    routes = [
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/lessonplans")
    ]

    assert routes == []


def test_evaluations_router_is_not_registered():
    """#530: 화면에서 부르지 않던 /api/evaluations 를 지웠다."""
    routes = [
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/evaluations")
    ]

    assert routes == []


def test_qna_router_has_only_screen_routes():
    """#542: 화면이 부르지 않던 POST /sessions, /sessions/{id}/ask 를 지웠다."""
    routes = sorted(
        f"{','.join(sorted(route.methods))} {route.path}"
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/qna")
    )

    assert routes == [
        "GET /api/qna/sessions",
        "GET /api/qna/sessions/{session_id}/history",
        "POST /api/qna/{document_id:path}",
    ]


def test_removed_qna_session_routes_still_need_login():
    client = TestClient(app)
    for path, body in [
        ("sessions", {"lessonplan_filename": "x.pdf"}),
        ("sessions", {"question": "질문"}),
        ("sessions/1/ask", {"question": "질문"}),
    ]:
        response = client.post(f"/api/qna/{path}", json=body)
        assert response.status_code == 401, (path, response.text)
