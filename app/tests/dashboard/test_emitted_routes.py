"""spec-113 step 5 (§4.4): the API emits the new routes, not the ones that now redirect."""

from app.application.workflows import _INSIGHT_ENTITY_ROUTES

# Routes that exist in the web app after the reshape (the web side has a test that walks these).
RESHAPED = {
    "/",
    "/money",
    "/money/accounts",
    "/money/budget",
    "/money/spending",
    "/portfolio",
    "/todo",
    "/health",
    "/notifications",
    "/settings/data",
}
RETIRED = ("/spending", "/summaries", "/imports", "/exports", "/investing", "/net-worth")


def test_insight_entity_routes_point_at_the_new_pages():
    assert _INSIGHT_ENTITY_ROUTES["spending_category_anomaly"] == "/money/spending"
    assert _INSIGHT_ENTITY_ROUTES["spending_budget_pace"] == "/money/budget"
    assert _INSIGHT_ENTITY_ROUTES["spending_category_recurring"] == "/money/budget"


def test_no_insight_route_uses_a_retired_path():
    for route in _INSIGHT_ENTITY_ROUTES.values():
        assert route in RESHAPED, route
        assert not route.startswith(RETIRED)
