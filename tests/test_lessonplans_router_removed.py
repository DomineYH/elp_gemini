"""Legacy /api/lessonplans router registration tests."""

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
