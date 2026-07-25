from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_legacy_ai_assist_routes_are_gone_and_non_executable():
    source = (ROOT / "api" / "ai_chat.py").read_text(encoding="utf-8")

    for route in (
        "/api/ai/explain",
        "/api/ai/summarize",
        "/api/ai/suggest",
        "/api/ai/cases",
    ):
        assert route in source
    assert "endpoint_gone" in source
    assert "execute_arthas_command" not in source
    assert "_get_connection_info" not in source
    assert "_sync_chat" not in source
    assert "_stream_chat" not in source
