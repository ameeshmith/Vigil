"""Regression test: the caller's Groq API key must never be written to checkpoints."""
import sqlite3
import pytest
from unittest.mock import patch, AsyncMock
from langgraph.types import Command

from agent.state import AgentState
from agent.graph import build_safety_agent_graph, make_run_config, get_api_key, AsyncCapableSqliteSaver
from mcp_server.query_router import ParsedClinicalQuery

SECRET = "gsk_TEST_SECRET_must_never_hit_disk_0123456789abcdefABCDEF"


def test_api_key_not_a_state_field():
    assert "api_key" not in AgentState.model_fields


def test_run_config_roundtrip_and_masking():
    config = make_run_config("t1", SECRET)
    assert get_api_key(config) == SECRET
    assert SECRET not in repr(config) and SECRET not in str(config)
    assert get_api_key(make_run_config("t2", None)) is None
    assert get_api_key(None) is None


@pytest.mark.asyncio
async def test_api_key_absent_from_sqlite_checkpoints(tmp_path):
    db_path = tmp_path / "checkpoints.db"
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    graph = build_safety_agent_graph(checkpointer=AsyncCapableSqliteSaver(conn))
    thread_id = "key_leak_test"

    keys_seen = []

    def fake_get_chat_model(*args, api_key=None, **kwargs):
        keys_seen.append(api_key)
        return object()

    async def fake_llm(*args, **kwargs):
        class Msg:
            content = '["RHABDOMYOLYSIS"]'
            invalid_tool_calls = []
        return Msg()

    parsed = ParsedClinicalQuery(is_in_domain=True, raw_query="MockDrug", primary_drug="MockDrug")
    reactions = {"reactions": [{"reaction": "RHABDOMYOLYSIS", "count": 150}] * 5, "source_url": "u"}
    totals = {"a": 50, "b": 950, "c": 100, "d": 98900, "source_urls": ["u"]}
    label = {"is_in_label": False, "label_status": "UNLABELED", "source_url": "u"}
    sections = {"has_label": False, "sections": {}}

    with patch("agent.graph.parse_clinical_query", new=AsyncMock(return_value=parsed)), \
         patch("agent.graph.openfda.search_faers_reactions", new=AsyncMock(return_value=reactions)), \
         patch("agent.graph.openfda.get_faers_totals", new=AsyncMock(return_value=totals)), \
         patch("agent.graph.openfda.check_reaction_in_label", new=AsyncMock(return_value=label)), \
         patch("agent.graph.openfda.get_label_sections", new=AsyncMock(return_value=sections)), \
         patch("agent.graph.pubmed.search_pubmed", new=AsyncMock(return_value={"articles": []})), \
         patch("agent.graph.get_chat_model", side_effect=fake_get_chat_model), \
         patch("agent.graph.call_llm_with_resilience", side_effect=fake_llm):

        state = AgentState(drug="MockDrug", run_id=thread_id)
        await graph.ainvoke(state.model_dump(), config=make_run_config(thread_id, SECRET))
        assert graph.get_state({"configurable": {"thread_id": thread_id}}).next == ("human_review",)

        # Resume with investigate_more so LLM nodes run again on the resumed leg
        await graph.ainvoke(Command(resume={"action": "investigate_more"}),
                            config=make_run_config(thread_id, SECRET))

    # The key still reached the LLM-calling nodes on both legs...
    assert keys_seen and all(k == SECRET for k in keys_seen)

    # ...but appears nowhere in the persisted checkpoint database.
    conn.commit()
    conn.close()
    raw = db_path.read_bytes()
    for suffix in ("-wal", "-shm"):
        side = tmp_path / f"checkpoints.db{suffix}"
        if side.exists():
            raw += side.read_bytes()
    assert SECRET.encode() not in raw
