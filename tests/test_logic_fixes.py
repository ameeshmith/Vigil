"""Regression tests for agent logic fixes: HITL gate, planner, deepening, revisions, router."""
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from langgraph.checkpoint.memory import MemorySaver

from agent.state import AgentState, ReactionEvidence
from agent.graph import build_safety_agent_graph, planner_node, investigator_node, route_critic
from mcp_server.openfda_client import OpenFDAClient
from mcp_server.query_router import parse_clinical_query


class _Msg:
    def __init__(self, content):
        self.content = content
        self.invalid_tool_calls = []


def _evidence(reaction, **kw):
    base = dict(reaction=reaction, a=50, b=950, c=100, d=98900, prr=3.0, chi_square=50.0, signal_flag=True)
    base.update(kw)
    return ReactionEvidence(**base)


# --- Human review gate -------------------------------------------------------

@pytest.mark.asyncio
async def test_signal_only_in_indications_still_pauses_for_review():
    """is_in_label=True via Indications must NOT count as a labeled risk."""
    graph = build_safety_agent_graph(checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "hitl_indication"}}
    totals = {"a": 50, "b": 950, "c": 100, "d": 98900, "source_urls": []}
    label = {"is_in_label": True, "label_status": "INDICATION_USAGE",
             "exact_fda_document_section": "Indications and Usage", "is_explicitly_adverse_reaction": False}

    with patch("agent.graph.parse_clinical_query", new=AsyncMock(return_value=MagicMock(
             is_in_domain=True, resolved_generic="", primary_drug="MockDrug", clinical_intent="",
             is_placebo_question=False, reported_reactions=[]))), \
         patch("agent.graph.openfda.search_faers_reactions", new=AsyncMock(return_value={"reactions": [{"reaction": "PAIN", "count": 9}] * 5})), \
         patch("agent.graph.openfda.get_faers_totals", new=AsyncMock(return_value=totals)), \
         patch("agent.graph.openfda.check_reaction_in_label", new=AsyncMock(return_value=label)), \
         patch("agent.graph.openfda.get_label_sections", new=AsyncMock(return_value={"sections": {}})), \
         patch("agent.graph.pubmed.search_pubmed", new=AsyncMock(return_value={"articles": []})), \
         patch("agent.graph.call_llm_with_resilience", new=AsyncMock(return_value=_Msg('["PAIN"]'))):
        await graph.ainvoke(AgentState(drug="MockDrug").model_dump(), config=config)

    snap = graph.get_state(config)
    assert snap.next == ("human_review",)
    assert "PAIN" in snap.tasks[0].interrupts[0].value["reason"]


# --- Planner -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_planner_honors_user_specified_event():
    state = AgentState(drug="X", normalized_drug="X", selected_reactions=["Pancreatitis"],
                       candidate_reactions=[{"reaction": "NAUSEA", "count": 10}])
    llm = AsyncMock()
    with patch("agent.graph.call_llm_with_resilience", new=llm):
        out = await planner_node(state)
    assert out["selected_reactions"] == ["PANCREATITIS"]
    llm.assert_not_called()


@pytest.mark.asyncio
async def test_planner_drops_reactions_not_in_faers_candidates():
    state = AgentState(drug="X", normalized_drug="X", candidate_reactions=[
        {"reaction": "RHABDOMYOLYSIS", "count": 10}, {"reaction": "NAUSEA", "count": 5}])
    with patch("agent.graph.call_llm_with_resilience",
               new=AsyncMock(return_value=_Msg('["INVENTED REACTION", "RHABDOMYOLYSIS"]'))):
        out = await planner_node(state)
    assert out["selected_reactions"] == ["RHABDOMYOLYSIS"]


# --- Critic revisions ----------------------------------------------------------

def test_route_critic_respects_max_revisions():
    s = AgentState(drug="X", critic_passes=False, critic_loop_count=2, max_revisions=3)
    assert route_critic(s) == "writer"
    s.critic_loop_count = 3
    assert route_critic(s) == "human_review"
    # Default (2) preserves the original behaviour
    assert route_critic(AgentState(drug="X", critic_loop_count=2)) == "human_review"
    assert route_critic(AgentState(drug="X", critic_loop_count=1)) == "writer"


# --- Investigate more ------------------------------------------------------------

@pytest.mark.asyncio
async def test_investigate_more_adds_new_reactions_and_resets_loop():
    state = AgentState(
        drug="X", normalized_drug="X", review_status="investigate_more",
        critic_loop_count=2, critic_passes=True,
        selected_reactions=["RHABDOMYOLYSIS"],
        evidence={"RHABDOMYOLYSIS": _evidence("RHABDOMYOLYSIS")},
        candidate_reactions=[{"reaction": r, "count": 1} for r in
                             ["RHABDOMYOLYSIS", "MYALGIA", "HEPATITIS", "PANCREATITIS", "RASH"]],
    )
    totals = AsyncMock(return_value={"a": 5, "b": 5, "c": 5, "d": 5, "source_urls": []})
    with patch("agent.graph.openfda.get_label_sections", new=AsyncMock(return_value={"sections": {}})), \
         patch("agent.graph.openfda.get_faers_totals", new=totals), \
         patch("agent.graph.openfda.check_reaction_in_label", new=AsyncMock(return_value={"label_status": "UNLABELED"})), \
         patch("agent.graph.pubmed.search_pubmed", new=AsyncMock(return_value={"articles": []})):
        out = await investigator_node(state)

    assert out["selected_reactions"] == ["RHABDOMYOLYSIS", "MYALGIA", "HEPATITIS", "PANCREATITIS"]
    assert set(out["evidence"]) == {"RHABDOMYOLYSIS", "MYALGIA", "HEPATITIS", "PANCREATITIS"}
    # Existing evidence is reused, not re-fetched
    assert totals.await_count == 3
    assert out["review_status"] == "pending"
    assert out["critic_loop_count"] == 0 and out["critic_passes"] is False


# --- Label matching --------------------------------------------------------------

def test_specific_phrase_beats_loose_fragment_match():
    sections = {
        "boxed_warning": "WARNING: RISK OF ACUTE LIVER FAILURE.",
        "overdosage": "Massive overdosage may cause acute liver necrosis.",
    }
    res = OpenFDAClient().evaluate_reaction_against_sections("Acetaminophen", "liver necrosis", sections)
    assert res["label_status"] == "OVERDOSE_ONLY"
    assert res["section"] == "overdosage"
    # The looser Boxed Warning hit is still reported as a secondary match
    assert "Boxed Warning" in res["all_matched_sections"]


# --- Query router ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_router_skips_llm_without_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with patch("agent.llm.get_chat_model", side_effect=AssertionError("LLM must not be called")):
        res = await parse_clinical_query("Zorvexa 20mg tablet side effects")
    assert res.is_in_domain is True


@pytest.mark.asyncio
@pytest.mark.parametrize("query,expected", [
    ("Is my nausea on metformin real or placebo?", True),
    ("is the rash from metformin real", True),
    ("metformin really bad nausea", False),
    ("metformin with cereal causes nausea", False),
])
async def test_placebo_detection_whole_words(monkeypatch, query, expected):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    res = await parse_clinical_query(query)
    assert res.is_placebo_question is expected
