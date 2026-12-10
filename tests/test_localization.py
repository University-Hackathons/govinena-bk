"""Feature 14: preferred language, localized explanations and unchanged financial values."""

import re
from uuid import UUID

import pytest
from sqlalchemy import select
from test_comparisons import HEADERS, M1, M2, PAYLOAD, A, comparison_app
from test_monitoring import add_price, client, tick

from app.agents import explanations
from app.agents.explanations import FALLBACK_WARNING, TRANSLATIONS, localize
from app.agents.market_reasoner import PHRASES, GroundedExplanation
from app.models import FarmerProfile, MonitoredRecommendation

assert comparison_app and client
OTHER = {"Authorization": "Bearer b"}
SINHALA = re.compile(r"[඀-෿]")
TAMIL = re.compile(r"[஀-௿]")
FINANCIAL = (
    "market_id",
    "rank",
    "expected_saleable_quantity_kg",
    "expected_gross_revenue_lkr",
    "transport_cost_lkr",
    "total_cost_lkr",
    "expected_net_proceeds_lkr",
)


def set_language(app, language):
    with app.state.session_factory() as session:
        session.get(FarmerProfile, A).preferred_language = language
        session.commit()


def run(client, **changes):
    created = client.post(
        "/api/v1/agent/recommendations",
        headers=HEADERS,
        json=PAYLOAD | {"market_ids": [M1, M2]} | changes,
    )
    assert created.status_code == 202, created.text
    body = client.get(f"/api/v1/agent/runs/{created.json()['id']}", headers=HEADERS).json()
    assert body["status"] == "completed", body
    return body


def test_every_allowlisted_sentence_has_reviewed_translations():
    allowed = GroundedExplanation.model_fields["sentences"].annotation.__args__[0].__args__
    assert set(PHRASES) == set(allowed) == set(TRANSLATIONS)
    for english, translated in TRANSLATIONS.items():
        assert SINHALA.search(translated["si"]) and TAMIL.search(translated["ta"]), english
        # Translations never introduce numbers.
        assert not re.search(r"\d", translated["si"] + translated["ta"])


def test_localize_languages_and_fallbacks(monkeypatch):
    assert localize(PHRASES[:2], "en") == (" ".join(PHRASES[:2]), "en", False)
    text, language, failed = localize(PHRASES[:2], "si")
    assert language == "si" and not failed and SINHALA.search(text)
    assert localize(PHRASES[:2], "ta")[1] == "ta"
    assert localize(PHRASES[:2], "fr") == (" ".join(PHRASES[:2]), "en", False)
    assert localize(PHRASES[:2], None)[1] == "en"
    monkeypatch.setitem(explanations.TRANSLATIONS, PHRASES[0], {"si": " "})
    assert localize(PHRASES[:2], "si") == (" ".join(PHRASES[:2]), "en", True)
    monkeypatch.delitem(explanations.TRANSLATIONS, PHRASES[0])
    assert localize(PHRASES[:2], "ta") == (" ".join(PHRASES[:2]), "en", True)


def test_profile_language_is_included_in_requests_and_explanations(client, comparison_app):
    set_language(comparison_app, "si")
    body = run(client)
    assert body["constraints"]["language"] == "si"
    recommendation = body["recommendation"]
    assert recommendation["explanation_language"] == "si"
    assert SINHALA.search(recommendation["explanation"])
    assert not re.search(r"[A-Za-z]", recommendation["explanation"])
    assert recommendation["explanation_en"] == " ".join(PHRASES)
    # Identifiers stay machine-readable and language independent.
    assert recommendation["market_id"] == M1
    assert body["status"] == "completed" and body["approval"] == "pending"
    explicit = run(client, language="ta")
    assert explicit["constraints"]["language"] == "ta"
    assert TAMIL.search(explicit["recommendation"]["explanation"])


def test_financial_values_identical_across_languages(client):
    results = {language: run(client, language=language) for language in ("en", "si", "ta")}
    english = results["en"]
    assert english["recommendation"]["explanation"] == " ".join(PHRASES)
    for language in ("si", "ta"):
        other = results[language]
        assert (
            other["recommendation"]["expected_net_proceeds_lkr"]
            == (english["recommendation"]["expected_net_proceeds_lkr"])
        )
        assert other["recommendation"]["explanation"] != english["recommendation"]["explanation"]
        for key in ("eligible", "excluded"):
            assert [{f: row.get(f) for f in FINANCIAL} for row in other["comparison"][key]] == [
                {f: row.get(f) for f in FINANCIAL} for row in english["comparison"][key]
            ]


def test_translation_failure_uses_safe_english_fallback(client, monkeypatch):
    monkeypatch.setattr(explanations, "TRANSLATIONS", {})
    body = run(client, language="ta")
    assert body["recommendation"]["explanation_language"] == "en"
    assert body["recommendation"]["explanation"] == " ".join(PHRASES)
    assert FALLBACK_WARNING in body["warnings"]
    assert body["status"] == "completed"


@pytest.mark.parametrize("language", ["fr", "SI", "", 1])
def test_invalid_request_language_rejected(client, language):
    result = client.post(
        "/api/v1/agent/recommendations",
        headers=HEADERS,
        json=PAYLOAD | {"language": language},
    )
    assert result.status_code == 422


def test_language_endpoint_persists_and_validates(client, comparison_app):
    url = "/api/v1/farmer/profile/language"
    saved = client.put(url, headers=HEADERS, json={"preferred_language": "ta"})
    assert saved.status_code == 200 and saved.json()["preferred_language"] == "ta"
    assert saved.headers["cache-control"] == "no-store"
    assert (
        client.get("/api/v1/farmer/profile", headers=HEADERS).json()["preferred_language"] == "ta"
    )
    with comparison_app.state.session_factory() as session:
        profile = session.scalar(select(FarmerProfile).where(FarmerProfile.user_id == A))
        assert profile.preferred_language == "ta" and profile.district == "Kandy"
    for bad in ({"preferred_language": "fr"}, {}, {"preferred_language": "si", "district": "x"}):
        assert client.put(url, headers=HEADERS, json=bad).status_code == 422
    assert client.put(url, headers=OTHER, json={"preferred_language": "si"}).status_code == 404
    assert client.put(url, json={"preferred_language": "si"}).status_code == 401


def test_monitoring_reinvocation_keeps_language(client, comparison_app):
    first = run(client, language="ta")
    accepted = client.post(
        f"/api/v1/agent/runs/{first['id']}/decision",
        headers=HEADERS,
        json={"revision": first["revision"], "action": "accept"},
    )
    assert accepted.status_code == 200
    monitor = client.post("/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": first["id"]})
    assert monitor.status_code in (200, 201), monitor.text
    add_price(comparison_app)
    assert tick(comparison_app)["outcomes"] == ["revision_proposed"]
    detail = client.get(f"/api/v1/monitoring/{monitor.json()['id']}", headers=HEADERS).json()
    with comparison_app.state.session_factory() as session:
        stored = session.get(MonitoredRecommendation, UUID(detail["id"]))
        assert stored.constraints["language"] == "ta"
    assert TAMIL.search(detail["pending_revision"]["explanation"])
