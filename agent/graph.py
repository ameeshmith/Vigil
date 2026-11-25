import os
import time
import asyncio
import sqlite3
from typing import Dict, Any, List, Optional, Literal
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import interrupt, Command
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage
from langchain_core.runnables import RunnableConfig
from pydantic import SecretStr

from agent.state import AgentState, ReactionEvidence, FinalAssessment, SignalSummary
from agent.llm import get_chat_model, call_llm_with_resilience, generate_structured_assessment
from agent.guardrails import validate_assessment_guardrails
from agent.mcp_client import load_agent_mcp_tools, LOCAL_MCP_TOOLS
from mcp_server.stats import compute_disproportionality
from mcp_server.openfda_client import OpenFDAClient, strip_drug_dosage
from mcp_server.pubmed_client import PubMedClient
from mcp_server.query_router import parse_clinical_query
from mcp_server.event_classifier import classify_adverse_event

openfda = OpenFDAClient()
pubmed = PubMedClient()

def add_event(state: AgentState, node: str, event_type: str, message: str, data: Optional[Dict[str, Any]] = None):
    evt = {
        "node": node,
        "event_type": event_type,
        "message": message,
        "data": data or {},
        "timestamp": time.time()
    }
    state.events.append(evt)

API_KEY_CONFIG_FIELD = "groq_api_key"

# Label statuses that document a reaction as an established risk of the drug
LABELED_RISK_STATUSES = {
    "LABELED_ADVERSE_REACTION",
    "LABELED_BOXED_WARNING",
    "LABELED_WARNING_PRECAUTION",
}

def make_run_config(thread_id: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    """
    Build a LangGraph run config carrying the caller's API key out-of-band.

    The key must never live in AgentState: state is serialized into the SQLite
    checkpointer and into saved run files. It is also wrapped in SecretStr because
    LangGraph copies plain str/int/float/bool values from config["configurable"]
    into persisted checkpoint metadata; non-primitive values are skipped.
    """
    configurable: Dict[str, Any] = {"thread_id": thread_id}
    if api_key:
        configurable[API_KEY_CONFIG_FIELD] = SecretStr(api_key)
    return {"configurable": configurable}

def get_api_key(config: Optional[RunnableConfig]) -> Optional[str]:
    """Read the caller's API key from the run config (never from state)."""
    if not config:
        return None
    secret = (config.get("configurable") or {}).get(API_KEY_CONFIG_FIELD)
    if isinstance(secret, SecretStr):
        return secret.get_secret_value() or None
    return None

async def resolve_drug_active_ingredient(raw_drug: str, api_key: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Map international trade names, combination drugs, or dosage brands to active generic ingredients."""
    prompt = f"""You are a clinical pharmacologist.
Given drug name: '{raw_drug}':
1. Identify if this is a combination product or trade name (e.g. 'Naxdom 250' -> Naproxen + Domperidone).
2. Return the primary active generic ingredient that will have adverse event reports in FDA FAERS.
Respond strictly in JSON format:
{{"generic_name": "NAPROXEN", "notes": "Combination product: Naproxen + Domperidone"}}
If it is already a generic name, respond with:
{{"generic_name": "{raw_drug}", "notes": ""}}
"""
    try:
        llm = get_chat_model(temperature=0.0, api_key=api_key)
        res = await llm.ainvoke([
            SystemMessage(content="You are a clinical pharmacovigilance specialist. Output strictly JSON."),
            HumanMessage(content=prompt)
        ])
        content = res.content.strip()
        import json, re
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if match:
            return json.loads(match.group(0))
    except Exception:
        pass
    return None

async def intake_node(state: AgentState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
    """Normalize drug name and query initial FAERS reaction pool to ensure drug exists."""
    api_key = get_api_key(config)
    raw_query = state.drug.strip()
    add_event(state, "intake", "node_start", f"Initiating clinical intake and domain guardrail check for: '{raw_query}'")
    
    # 1. Parse clinical query and evaluate domain guardrail
    parsed = await parse_clinical_query(raw_query, api_key=api_key)
    
    if not parsed.is_in_domain:
        err_msg = (
            parsed.out_of_domain_reason or 
            "Vigil AI is a specialized clinical pharmacovigilance assistant. Non-pharmacological queries are not supported."
        )
        add_event(state, "intake", "error", err_msg)
        state.error = err_msg
        return {
            "normalized_drug": raw_query,
            "candidate_reactions": [],
            "error": err_msg,
            "events": state.events
        }

    # Populate clinical context
    state.clinical_intent = parsed.clinical_intent
    state.is_placebo_question = parsed.is_placebo_question
    state.reported_reactions = parsed.reported_reactions

    # Pre-select user's reported symptom if not already set
    if parsed.reported_reactions and not state.selected_reactions:
        state.selected_reactions = [r.strip().upper() for r in parsed.reported_reactions]

    # Resolve target drug
    target_drug = parsed.resolved_generic or parsed.primary_drug or raw_query
    clean_name = strip_drug_dosage(target_drug)
    state.normalized_drug = clean_name.title()

    # Tool call: search_faers_reactions
    add_event(state, "intake", "tool_call", f"Querying openFDA FAERS for top adverse reaction terms: '{clean_name}'", {
        "tool": "search_faers_reactions",
        "arguments": {"drug": clean_name, "limit": 15}
    })
    
    faers_res = await openfda.search_faers_reactions(clean_name, limit=15)
    source_url = faers_res.get("source_url", "")
    reactions = faers_res.get("reactions", [])
    
    # If not found or low report volume (< 5 reactions), attempt clinical generic resolution
    if len(reactions) < 5:
        add_event(state, "intake", "node_step", f"Low or zero reports for trade name '{clean_name}'. Resolving active pharmaceutical ingredients...")
        resolved = await resolve_drug_active_ingredient(raw_query, api_key=api_key)
        if resolved and resolved.get("generic_name") and resolved["generic_name"].strip().upper() != clean_name.upper():
            gen_name = resolved["generic_name"].strip().upper()
            add_event(state, "intake", "tool_call", f"Querying FAERS for resolved active generic ingredient: '{gen_name}'", {
                "tool": "search_faers_reactions",
                "arguments": {"drug": gen_name, "limit": 15}
            })
            faers_res_gen = await openfda.search_faers_reactions(gen_name, limit=15)
            gen_reactions = faers_res_gen.get("reactions", [])
            if gen_reactions:
                reactions = gen_reactions
                source_url = faers_res_gen.get("source_url", source_url)
                notes = resolved.get("notes", "")
                state.normalized_drug = gen_name.title()
                add_event(state, "intake", "node_step", f"Successfully resolved '{raw_query}' -> '{gen_name.title()}' ({len(reactions)} reaction terms found in FAERS). {notes}")

    add_event(state, "intake", "tool_result", f"Retrieved {len(reactions)} reaction candidates from openFDA", {
        "tool": "search_faers_reactions",
        "source_url": source_url,
        "reactions_sample": [r["reaction"] for r in reactions[:5]] if reactions else [],
        "count_reactions": len(reactions)
    })

    if not reactions:
        if "drug x" in raw_query.lower() or raw_query.lower() in ["x", "drug_x"]:
            err_msg = (
                "Query references a placeholder 'drug X'. OpenFDA FAERS tracks real-world pharmacovigilance reports for approved pharmaceutical products. "
                "To evaluate causality vs. placebo, please specify an actual pharmaceutical compound or medication (e.g., 'Atorvastatin', 'Ozempic', 'Metformin', 'Dolo 650')."
            )
        else:
            err_msg = f"No adverse event records found in openFDA FAERS for '{raw_query}'. FAERS predominantly tracks US-licensed brand names and generic active ingredients."
        add_event(state, "intake", "error", err_msg)
        return {
            "normalized_drug": state.normalized_drug,
            "candidate_reactions": [],
            "error": err_msg,
            "events": state.events
        }

    add_event(state, "intake", "node_end", f"Intake complete: {len(reactions)} candidate reactions discovered for {state.normalized_drug}.")

    # Audit drug formulation & combination status
    label_meta = await openfda.get_label_sections(clean_name)
    is_combo = label_meta.get("is_combination", False)
    active_ings = label_meta.get("active_ingredients", [])
    state.is_combination = is_combo
    state.active_ingredients = active_ings
    if is_combo:
        add_event(
            state, "intake", "node_step",
            f"Combination product identified: Active ingredients = {', '.join(active_ings)}. "
            "Safety evaluation will monitor for multi-component interaction without unilateral single-agent attribution."
        )

    return {
        "normalized_drug": state.normalized_drug,
        "is_combination": state.is_combination,
        "active_ingredients": state.active_ingredients,
        "candidate_reactions": reactions,
        "clinical_intent": state.clinical_intent,
        "is_placebo_question": state.is_placebo_question,
        "reported_reactions": state.reported_reactions,
        "selected_reactions": state.selected_reactions,
        "events": state.events
    }

async def planner_node(state: AgentState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
    """Safety scientist planner decides which reactions warrant investigation (up to 5)."""
    add_event(state, "planner", "node_start", "Planning safety surveillance priorities based on clinical risk profile...")
    
    if not state.candidate_reactions:
        return {"selected_reactions": []}

    # Honor reactions the user explicitly asked about (event= param or symptoms parsed
    # from the query). These are kept verbatim even if outside the FAERS top-N list.
    if state.selected_reactions:
        user_selected = list(dict.fromkeys(r.strip().upper() for r in state.selected_reactions if r.strip()))[:5]
        add_event(state, "planner", "node_end", f"Using user-specified reactions for investigation: {', '.join(user_selected)}", {
            "selected_reactions": user_selected,
            "source": "user"
        })
        return {"selected_reactions": user_selected, "events": state.events}

    candidate_text = "\n".join([f"- {r['reaction']}: {r['count']} reports" for r in state.candidate_reactions[:15]])
    
    prompt = f"""You are a pharmacovigilance safety scientist.
Drug under investigation: {state.normalized_drug}

Below are the top reported MedDRA adverse events in openFDA FAERS:
{candidate_text}

Task: Select up to 4 to 5 reactions that warrant rigorous safety investigation.
Prioritize:
1. Significant organ toxicities (e.g., hepatic, renal, cardiac, neurological, pancreatitis, rhabdomyolysis)
2. Serious immunological or cutaneous events
3. High-volume unexpected safety signals
Avoid prioritizing non-specific or mild symptoms (e.g., nausea, headache) unless they are clinically sentinel.

Respond ONLY with a JSON list of reaction names matching exactly the names from the list above.
Example: ["RHABDOMYOLYSIS", "ACUTE KIDNEY INJURY", "HEPATIC ENZYME INCREASED"]
"""
    llm = get_chat_model(temperature=0.0, api_key=get_api_key(config))
    try:
        response = await call_llm_with_resilience(
            llm=llm,
            messages=[
                SystemMessage(content="You are a clinical pharmacovigilance specialist. Always output valid JSON arrays."),
                HumanMessage(content=prompt)
            ]
        )
        content = response.content.strip()
        # Parse JSON array
        import json
        import re
        match = re.search(r"\[.*\]", content, re.DOTALL)
        if match:
            selected = json.loads(match.group(0))
        else:
            selected = [r["reaction"] for r in state.candidate_reactions[:4]]
    except Exception as e:
        # Fallback to top 4 candidate reactions
        selected = [r["reaction"] for r in state.candidate_reactions[:4]]

    # Keep only reactions that actually exist in the FAERS candidates (drop LLM inventions)
    valid_candidates = {r["reaction"].upper(): r["reaction"] for r in state.candidate_reactions}
    cleaned_selected = []
    if not isinstance(selected, list):
        selected = []
    for s in selected:
        s_upper = str(s).strip().upper()
        if s_upper in valid_candidates and valid_candidates[s_upper] not in cleaned_selected:
            cleaned_selected.append(valid_candidates[s_upper])

    if not cleaned_selected:
        cleaned_selected = [r["reaction"] for r in state.candidate_reactions[:3]]

    selected_final = cleaned_selected[:5]
    
    add_event(state, "planner", "node_end", f"Planner selected {len(selected_final)} high-priority reactions for investigation: {', '.join(selected_final)}", {
        "selected_reactions": selected_final
    })
    
    return {
        "selected_reactions": selected_final,
        "events": state.events
    }

async def investigator_node(state: AgentState) -> Dict[str, Any]:
    """
    Investigator Agent executing pharmacovigilance surveillance:
    For each selected reaction:
      1. get_faers_totals -> counts a, b, c, d
      2. compute_disproportionality -> PRR, ROR, 95% CIs, Pearson & Yates chi2, Evans signal_flag
      3. check_reaction_in_label -> checks FDA package insert with exact regulatory section attribution
      4. classify_adverse_event -> distinguishes true ADR from indication confounding, error, overdose, ineffectiveness
      5. search_pubmed -> queries peer-reviewed biomedical literature for corroborating evidence
    """
    drug = state.normalized_drug
    evidence_map = dict(state.evidence)
    selected = list(state.selected_reactions)
    extra_updates: Dict[str, Any] = {}

    # Human reviewer asked to deepen surveillance: extend to the next uninvestigated
    # FAERS candidates, and reset the critic loop + review gate for the new round.
    if state.review_status == "investigate_more":
        investigated = {r.upper() for r in evidence_map}
        additional = [
            r["reaction"] for r in state.candidate_reactions
            if r["reaction"].upper() not in investigated and r["reaction"].upper() not in {s.upper() for s in selected}
        ][:3]
        selected = selected + additional
        extra_updates = {
            "selected_reactions": selected,
            "review_status": "pending",
            "critic_loop_count": 0,
            "critic_passes": False,
            "critic_feedback": "",
        }
        msg = (f"Deepening investigation with {len(additional)} additional reactions: {', '.join(additional)}"
               if additional else "Deepening requested, but no further FAERS candidate reactions remain; re-auditing existing evidence.")
        add_event(state, "investigator", "node_step", msg, {"additional_reactions": additional})

    to_investigate = [r for r in selected if r not in evidence_map]
    add_event(state, "investigator", "node_start", f"Beginning rigorous statistical and regulatory investigation for {len(to_investigate)} reactions...")

    # Fetch complete label context once for clinical event classification
    label_meta = await openfda.get_label_sections(drug)
    indications_text = label_meta.get("sections", {}).get("indications_and_usage", "")
    adverse_text = label_meta.get("sections", {}).get("adverse_reactions", "")

    for reaction in to_investigate:
        # Step 1: Query FAERS 2x2 contingency counts
        add_event(state, "investigator", "tool_call", f"Calculating 2x2 contingency totals for {reaction}", {
            "tool": "get_faers_totals",
            "arguments": {"drug": drug, "reaction": reaction}
        })
        
        totals_res = await openfda.get_faers_totals(drug=drug, reaction=reaction)
        a = totals_res.get("a", 0)
        b = totals_res.get("b", 0)
        c = totals_res.get("c", 0)
        d = totals_res.get("d", 0)
        source_urls = list(totals_res.get("source_urls", []))

        add_event(state, "investigator", "tool_result", f"Contingency counts for {reaction}: a={a}, b={b}, c={c}, d={d}", {
            "tool": "get_faers_totals",
            "counts": {"a": a, "b": b, "c": c, "d": d},
            "source_urls": source_urls[:2]
        })

        # Step 2: Deterministic statistical calculations (Zero-LLM Math)
        add_event(state, "investigator", "tool_call", f"Computing Evans disproportionality metrics for {reaction}", {
            "tool": "compute_disproportionality",
            "arguments": {"a": a, "b": b, "c": c, "d": d}
        })
        
        stats = compute_disproportionality(a=a, b=b, c=c, d=d)
        prr = stats["prr"]
        ror = stats["ror"]
        chi2 = stats["chi_square"]
        chi2_pearson = stats.get("chi_square_pearson", chi2)
        chi2_yates = stats.get("chi_square_yates", chi2)
        signal_flag = stats["signal_flag"]
        signal_classification = stats.get("signal_classification", "NO_STATISTICAL_SIGNAL")

        add_event(state, "investigator", "tool_result", f"Disproportionality for {reaction}: PRR={prr}, ROR={ror}, Chi2={chi2}, Classification={signal_classification}", {
            "tool": "compute_disproportionality",
            "metrics": stats
        })

        # Step 3: FDA label verification with exact section attribution
        add_event(state, "investigator", "tool_call", f"Auditing FDA approved label sections for {reaction}", {
            "tool": "check_reaction_in_label",
            "arguments": {"drug": drug, "reaction": reaction}
        })
        
        label_res = await openfda.check_reaction_in_label(drug=drug, reaction=reaction)
        is_in_label = label_res.get("is_in_label", False)
        is_explicit_adr = label_res.get("is_explicitly_adverse_reaction", False)
        label_status = label_res.get("label_status", "UNLABELED")
        exact_section = label_res.get("exact_fda_document_section", "None")
        supporting_text = label_res.get("supporting_text", "")
        classification_evidence = label_res.get("classification_of_evidence", "")
        if label_res.get("source_url"):
            source_urls.append(label_res.get("source_url"))

        add_event(state, "investigator", "tool_result", f"Label check for {reaction}: Status={label_status} (Section: {exact_section})", {
            "tool": "check_reaction_in_label",
            "label_status": label_status,
            "section": exact_section,
            "is_explicitly_adverse_reaction": is_explicit_adr,
            "snippet": supporting_text[:180] + ("..." if len(supporting_text) > 180 else "")
        })

        # Step 4: Adverse Event Clinical Categorization (ADR vs Indication vs Error vs Overdose vs Ineffectiveness)
        clinical_class = classify_adverse_event(
            reaction=reaction,
            drug=drug,
            indications_text=indications_text,
            adverse_reactions_text=adverse_text,
            clinical_intent=state.clinical_intent
        )
        event_clinical_type = clinical_class["classification"]
        event_clinical_rationale = clinical_class["clinical_rationale"]
        is_confounding_risk = clinical_class["is_confounding_risk"]

        add_event(state, "investigator", "node_step", f"Clinical classification for {reaction}: {event_clinical_type} (Confounding risk: {is_confounding_risk})", {
            "classification": event_clinical_type,
            "rationale": event_clinical_rationale
        })

        # Step 5: PubMed literature search for flagged signals or unlabeled reactions
        pubmed_articles = []
        if signal_flag or label_status == "UNLABELED" or not is_explicit_adr:
            pubmed_query = f"{drug} {reaction} adverse event"
            add_event(state, "investigator", "tool_call", f"Searching PubMed for clinical literature: '{pubmed_query}'", {
                "tool": "search_pubmed",
                "arguments": {"query": pubmed_query, "max_results": 3}
            })
            
            pubmed_res = await pubmed.search_pubmed(query=pubmed_query, max_results=3)
            pubmed_articles = pubmed_res.get("articles", [])
            if pubmed_res.get("search_url"):
                source_urls.append(pubmed_res.get("search_url"))

            add_event(state, "investigator", "tool_result", f"Found {len(pubmed_articles)} PubMed publications for {reaction}", {
                "tool": "search_pubmed",
                "articles": [{"pmid": a["pmid"], "title": a["title"]} for a in pubmed_articles]
            })

        evidence_map[reaction] = ReactionEvidence(
            reaction=reaction,
            a=a,
            b=b,
            c=c,
            d=d,
            total_drug=a + b,
            total_reaction=a + c,
            n_total=a + b + c + d,
            prr=prr,
            prr_ci_lower=stats["prr_ci_lower"],
            prr_ci_upper=stats["prr_ci_upper"],
            ror=ror,
            ror_ci_lower=stats["ror_ci_lower"],
            ror_ci_upper=stats["ror_ci_upper"],
            chi_square=chi2,
            chi_square_pearson=chi2_pearson,
            chi_square_yates=chi2_yates,
            signal_flag=signal_flag,
            signal_classification=signal_classification,
            event_clinical_type=event_clinical_type,
            event_clinical_rationale=event_clinical_rationale,
            is_confounding_risk=is_confounding_risk,
            is_in_label=is_in_label,
            is_explicitly_adverse_reaction=is_explicit_adr,
            label_status=label_status,
            label_section=exact_section,
            exact_fda_document_section=exact_section,
            label_snippet=supporting_text,
            supporting_text=supporting_text,
            classification_of_evidence=classification_evidence,
            pubmed_articles=pubmed_articles,
            source_urls=list(set(source_urls))
        )

    add_event(state, "investigator", "node_end", f"Investigation completed for {len(evidence_map)} reactions.")
    return {
        "evidence": evidence_map,
        "events": state.events,
        **extra_updates
    }

async def writer_node(state: AgentState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
    """Report Generation Agent: produces the structured 13-section safety assessment."""
    add_event(state, "writer", "node_start", "Drafting structured 13-section pharmacovigilance safety assessment...")
    
    # Compile factual context from evidence
    lines = []
    signals_data = []
    citations_set = set()
    faers_counts_list = []
    disproportionality_list = []
    pubmed_evidence_list = []

    for rxn, ev in state.evidence.items():
        flag_text = f"{ev.signal_classification} (Evans: PRR={ev.prr}, a={ev.a}, Chi2={ev.chi_square})"
        label_text = f"{ev.label_status} ({ev.exact_fda_document_section})"
        
        lines.append(
            f"Reaction: {rxn}\n"
            f"- Clinical Category: {ev.event_clinical_type} (Confounding risk: {ev.is_confounding_risk})\n"
            f"- Clinical Rationale: {ev.event_clinical_rationale}\n"
            f"- FAERS Counts: a={ev.a}, b={ev.b}, c={ev.c}, d={ev.d}, Total Drug={ev.total_drug}, Total Reaction={ev.total_reaction}\n"
            f"- Statistics: PRR={ev.prr} (95% CI: {ev.prr_ci_lower}-{ev.prr_ci_upper}), "
            f"ROR={ev.ror} (95% CI: {ev.ror_ci_lower}-{ev.ror_ci_upper}), "
            f"Pearson Chi2={ev.chi_square_pearson}, Yates Chi2={ev.chi_square_yates}\n"
            f"- Signal Status: {flag_text}\n"
            f"- FDA Label Status: {label_text} (Explicit ADR: {ev.is_explicitly_adverse_reaction})\n"
            f"- Label Supporting Text: {ev.supporting_text or 'None'}\n"
        )

        faers_counts_list.append({
            "reaction": rxn,
            "a": ev.a, "b": ev.b, "c": ev.c, "d": ev.d,
            "total_drug": ev.total_drug,
            "total_reaction": ev.total_reaction
        })

        disproportionality_list.append({
            "reaction": rxn,
            "prr": ev.prr, "prr_ci_lower": ev.prr_ci_lower, "prr_ci_upper": ev.prr_ci_upper,
            "ror": ev.ror, "ror_ci_lower": ev.ror_ci_lower, "ror_ci_upper": ev.ror_ci_upper,
            "chi_square_pearson": ev.chi_square_pearson,
            "chi_square_yates": ev.chi_square_yates,
            "signal_classification": ev.signal_classification
        })

        if ev.pubmed_articles:
            art_strs = [f"PMID {art['pmid']}: {art['title']} ({art['url']})" for art in ev.pubmed_articles]
            lines.append("- PubMed Evidence: " + "; ".join(art_strs))
            for art in ev.pubmed_articles:
                citations_set.add(art["url"])
                pubmed_evidence_list.append({
                    "reaction": rxn,
                    "pmid": art.get("pmid"),
                    "title": art.get("title"),
                    "url": art.get("url")
                })

        for u in ev.source_urls:
            citations_set.add(u)

        signals_data.append(SignalSummary(
            reaction=rxn,
            prr=ev.prr,
            ror=ev.ror,
            chi_square=ev.chi_square,
            signal_flag=ev.signal_flag,
            signal_classification=ev.signal_classification,
            event_clinical_type=ev.event_clinical_type,
            is_in_label=ev.is_in_label,
            is_explicitly_adverse_reaction=ev.is_explicitly_adverse_reaction,
            label_status=ev.label_status,
            exact_fda_document_section=ev.exact_fda_document_section or "None",
            clinical_note=f"PRR {ev.prr}, ROR {ev.ror}. {ev.label_status} ({ev.exact_fda_document_section}). Category: {ev.event_clinical_type}."
        ))

    evidence_summary = "\n".join(lines)
    critic_notes = f"\nPrevious Critic Feedback: {state.critic_feedback}" if state.critic_feedback else ""

    combo_info = (
        f"Drug Composition: Combination Product ({', '.join(state.active_ingredients)})"
        if state.is_combination else f"Drug Composition: Monotherapy ({state.normalized_drug})"
    )

    clinical_focus = ""
    if state.is_placebo_question or "placebo" in (state.clinical_intent or "").lower():
        clinical_focus = """
SPECIAL CLINICAL INQUIRY:
The clinician or user specifically inquired about causality vs. placebo effect or background incidence.
In your detailed findings, dedicate an explicit subsection to:
- Analyzing whether the reported symptom shows genuine statistical disproportionality in FAERS (PRR >= 2.0, chi2 >= 4.0).
- Confirming whether the symptom is an established, labeled adverse reaction in the FDA package insert or an unverified event.
- Contrasting true pharmacodynamic adverse reactions with non-specific background incidence or nocebo/placebo phenomena commonly seen in clinical trials.
- Emphasizing that spontaneous reporting (FAERS) shows correlation and statistical disproportionality, but cannot prove individual clinical causation without formal epidemiological incidence denominators.
"""

    prompt = f"""You are a senior regulatory pharmacovigilance safety scientist drafting a formal 13-section safety dossier.
Drug: {state.normalized_drug}
{combo_info}
Clinical Intent: {state.clinical_intent or 'Comprehensive post-marketing safety evaluation'}

GROUND TRUTH TOOL EVIDENCE (Strictly adhere to these exact numbers; never invent or modify statistics):
{evidence_summary}
{critic_notes}
{clinical_focus}

MANDATORY 13-SECTION DOSSIER STRUCTURE:
You must format your report with the following 13 numbered sections:
### 1. Drug Identification
State generic name, trade names, active pharmaceutical ingredients, and whether this is a combination drug.
### 2. Investigation Summary
Concise executive summary of the safety investigation scope and key signals.
### 3. Adverse Event Findings
Overview of prioritized MedDRA reaction terms.
### 4. FAERS Report Counts
Present exact observed counts (a, b, c, d, total drug reports, total reaction reports) matching ground truth.
### 5. Disproportionality Metrics (PRR & ROR)
Report PRR and ROR values for each reaction.
### 6. Confidence Intervals
Report exact 95% Confidence Intervals for PRR and ROR.
### 7. Chi-Square Analysis
Report Pearson Chi-Square and Yates' continuity-corrected Chi-Square.
### 8. Signal Classification
State whether Evans Criteria (PRR >= 2, a >= 3, Chi2 >= 4) is met and classify each signal.
### 9. Clinical Interpretation
Distinguish actual adverse reactions from drug indications (confounding by indication), treatment failures, medication errors, overdose, and withdrawal.
### 10. FDA Label Verification
Detail exact FDA label section, supporting text, and whether explicitly listed as an adverse reaction.
### 11. PubMed Evidence
Cite real PMIDs and study titles retrieved by the investigator tool. Do not invent citations.
### 12. Limitations & Uncertainty
State mandatory spontaneous reporting limitations: absence of true population incidence denominators, underreporting, reporting bias, duplicate reports, and that statistical disproportionality does not establish medical causation.
### 13. Recommendations for Further Investigation
Actionable clinical guidance for healthcare providers and safety review boards.

Write the complete structured report.
"""
    llm = get_chat_model(temperature=0.0, api_key=get_api_key(config))
    try:
        response = await call_llm_with_resilience(
            llm=llm,
            messages=[
                SystemMessage(content="You are a meticulous pharmacovigilance scientist. Stick strictly to verified tool evidence and avoid fabricating any numbers."),
                HumanMessage(content=prompt)
            ]
        )
        draft_text = response.content.strip()
    except Exception as e:
        draft_text = f"Automated Safety Assessment for {state.normalized_drug}:\n\nEvidence Summary:\n{evidence_summary}\n\nLimitations: FAERS spontaneous reporting represents unverified reports, subject to bias and absence of incidence denominators."

    # Guarantee mandatory limitations block presence in draft
    mandatory_limitations_footer = (
        "\n\n### Limitations\n"
        "FAERS data reflects spontaneous voluntary reporting and cannot establish definitive medical causation or causality. "
        "The lack of denominator data precludes calculating true population incidence rates, and reports are subject to notoriety bias, underreporting, and duplicate submissions."
    )
    lower_draft = draft_text.lower()
    if not any(w in lower_draft for w in ["causation", "causality", "causal"]) or "spontaneous" not in lower_draft:
        draft_text = draft_text + mandatory_limitations_footer

    # Generate structured FinalAssessment with 13-section fields
    structured = FinalAssessment(
        drug=state.normalized_drug,
        is_combination=state.is_combination,
        active_ingredients=state.active_ingredients,
        executive_summary=f"Safety review for {state.normalized_drug} assessing {len(state.evidence)} MedDRA adverse event terms.",
        investigation_summary=f"Surveillance of {len(state.evidence)} reactions for {state.normalized_drug}.",
        adverse_event_findings=f"Evaluated reactions: {', '.join(state.evidence.keys())}.",
        faers_report_counts=faers_counts_list,
        disproportionality_statistics=disproportionality_list,
        signal_classification_summary=f"Evaluated {len(signals_data)} reactions against Evans Criteria.",
        clinical_interpretation="Evaluated for confounding by indication, medication errors, and classical adverse drug reactions.",
        fda_label_verification="Cross-referenced against official FDA package insert sections.",
        pubmed_evidence=pubmed_evidence_list,
        limitations_and_uncertainty="Spontaneous reporting data lacks incidence denominators; cannot prove biological causation.",
        recommendations_for_further_investigation="Review identified signals with multi-disciplinary clinical pharmacovigilance teams.",
        signals=signals_data,
        detailed_findings=draft_text,
        clinical_recommendation="Periodic surveillance recommended; review flagged unlabeled events with clinical teams.",
        limitations="FAERS data represents spontaneous post-marketing reports and cannot establish definitive biological causation. Lacks patient incidence denominators; affected by underreporting, notoriety bias, and duplicate entries.",
        citations=list(citations_set)
    )

    add_event(state, "writer", "node_end", "Assessment draft compiled.", {
        "signals_count": len(signals_data),
        "citations_count": len(citations_set)
    })
    
    return {
        "draft": draft_text,
        "structured_assessment": structured,
        "events": state.events
    }

async def critic_node(state: AgentState) -> Dict[str, Any]:
    """Critic checks numeric fidelity against tool outputs, citation presence, and limitations."""
    add_event(state, "critic", "node_start", "Auditing safety assessment draft for statistical fidelity and compliance...")
    
    is_valid, issues = validate_assessment_guardrails(
        assessment_text=state.draft,
        evidence=state.evidence
    )

    loop_count = state.critic_loop_count + 1
    
    if is_valid:
        feedback = "Assessment verified: All numbers match verified tool evidence, citations present, mandatory limitations included."
        add_event(state, "critic", "critic_verdict", f"PASS: {feedback}", {
            "verdict": "PASS",
            "loop_count": loop_count
        })
        return {
            "critic_passes": True,
            "critic_feedback": feedback,
            "critic_loop_count": loop_count,
            "events": state.events
        }
    else:
        feedback = f"Quality audit failed ({len(issues)} issues): " + "; ".join(issues)
        add_event(state, "critic", "critic_verdict", f"RETRY: {feedback}", {
            "verdict": "FAIL",
            "issues": issues,
            "loop_count": loop_count
        })
        return {
            "critic_passes": False,
            "critic_feedback": feedback,
            "critic_loop_count": loop_count,
            "events": state.events
        }

def route_critic(state: AgentState) -> Literal["writer", "human_review"]:
    """Route after critic: if passed or the max_revisions budget is spent, proceed to human review; otherwise revise."""
    if state.critic_passes or state.critic_loop_count >= max(1, state.max_revisions):
        return "human_review"
    return "writer"

async def human_review_node(state: AgentState) -> Dict[str, Any]:
    """LangGraph interrupt before finalizing if any signal is unlabeled or evidence is thin."""
    add_event(state, "human_review", "node_start", "Evaluating human review criteria...")
    
    # A signal only counts as "labeled" if the label documents it as a risk. A match that
    # appears only under Indications, Overdosage, Contraindications or Drug Interactions
    # does not establish it as a known adverse reaction, so it still needs human review.
    unlabeled_signals = [
        ev.reaction for ev in state.evidence.values()
        if ev.signal_flag and ev.label_status not in LABELED_RISK_STATUSES
    ]
    has_unlabeled_signal = bool(unlabeled_signals)
    thin_evidence = any(ev.a < 10 for ev in state.evidence.values())
    
    needs_review = has_unlabeled_signal or thin_evidence

    if needs_review and state.review_status == "pending":
        reasons = []
        if has_unlabeled_signal:
            reasons.append(f"Unlabeled statistical safety signal detected: {', '.join(unlabeled_signals)}")
        if thin_evidence:
            reasons.append("Low report count (<10 reports)")
        reason_str = " & ".join(reasons)
        
        state.needs_human_review = True
        state.human_review_reason = reason_str
        
        add_event(state, "human_review", "interrupt", f"Pausing for human review: {reason_str}", {
            "reason": reason_str,
            "unlabeled_signals": unlabeled_signals
        })
        
        # LangGraph interrupt
        user_input = interrupt({
            "drug": state.normalized_drug,
            "reason": reason_str,
            "signals": [s.model_dump() for s in (state.structured_assessment.signals if state.structured_assessment else [])],
            "draft": state.draft
        })

        # When resumed with Command(resume=...):
        action = "approve"
        payload = {}
        if isinstance(user_input, dict):
            action = user_input.get("action", "approve")
            payload = user_input.get("payload", {})
        elif isinstance(user_input, str):
            action = user_input

        add_event(state, "human_review", "node_end", f"Human review resumed with decision: '{action}'", {
            "action": action
        })
        
        if action == "edit" and "edited_draft" in payload:
            return {
                "draft": payload["edited_draft"],
                "review_status": "edited",
                "needs_human_review": False,
                "events": state.events
            }
        elif action == "investigate_more":
            return {
                "review_status": "investigate_more",
                "needs_human_review": False,
                "events": state.events
            }
        else:
            return {
                "review_status": "approved",
                "needs_human_review": False,
                "events": state.events
            }

    state.review_status = "approved"
    state.needs_human_review = False
    add_event(state, "human_review", "node_end", "Human review gate cleared automatically (no unlabeled signals or thin evidence).")
    return {
        "review_status": "approved",
        "needs_human_review": False,
        "events": state.events
    }

def route_intake(state: AgentState) -> Literal["planner", END]:
    """If drug was not found or candidate reactions empty, terminate graph immediately."""
    if state.error or not state.candidate_reactions:
        return END
    return "planner"

def route_human_review(state: AgentState) -> Literal["investigator", END]:
    """If user requested more investigation, loop back to investigator; else terminate."""
    if state.review_status == "investigate_more":
        return "investigator"
    return END

class AsyncCapableSqliteSaver(SqliteSaver):
    """SQLite checkpointer supporting both synchronous and asynchronous LangGraph execution."""
    async def aget_tuple(self, config: Any) -> Any:
        return self.get_tuple(config)

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config: Any, writes: Any, task_id: str, task_path: str = "") -> Any:
        return self.put_writes(config, writes, task_id, task_path)

    async def alist(self, config: Any, *, filter: Optional[Dict[str, Any]] = None, before: Any = None, limit: Optional[int] = None):
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

def get_default_checkpointer() -> Any:
    """Provide persistent SQLite checkpointer so runs survive restarts."""
    try:
        data_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
        os.makedirs(data_dir, exist_ok=True)
        db_path = os.path.join(data_dir, "checkpoints.db")
        conn = sqlite3.connect(db_path, check_same_thread=False)
        return AsyncCapableSqliteSaver(conn)
    except Exception:
        return MemorySaver()

def build_safety_agent_graph(checkpointer: Optional[Any] = None):
    """Build the LangGraph workflow."""
    builder = StateGraph(AgentState)
    
    builder.add_node("intake", intake_node)
    builder.add_node("planner", planner_node)
    builder.add_node("investigator", investigator_node)
    builder.add_node("writer", writer_node)
    builder.add_node("critic", critic_node)
    builder.add_node("human_review", human_review_node)

    builder.add_edge(START, "intake")
    builder.add_conditional_edges("intake", route_intake)
    builder.add_edge("planner", "investigator")
    builder.add_edge("investigator", "writer")
    builder.add_edge("writer", "critic")
    builder.add_conditional_edges("critic", route_critic)
    builder.add_conditional_edges("human_review", route_human_review)

    if checkpointer is None:
        checkpointer = get_default_checkpointer()

    return builder.compile(checkpointer=checkpointer)

