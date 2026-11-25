import os
import re
import json
import asyncio
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field

from mcp_server.openfda_client import COMMON_DRUG_SYNONYMS, extract_drug_candidates, clean_drug_term

PHARMA_CORE_KEYWORDS = {
    "drug", "medicine", "medication", "pill", "tablet", "capsule", "injection",
    "dose", "dosage", "side effect", "sideeffect", "side-effect", "adverse",
    "reaction", "adverse event", "symptom", "toxicity", "toxic", "placebo",
    "nocebo", "clinical", "prescribed", "prescription", "patient", "treated",
    "treatment", "fda", "label", "boxed warning", "contraindication", "faers",
    "prr", "ror", "efficacy", "safety", "pharmacology", "pharmacovigilance",
    "syndrome", "disorder", "failure", "injury", "hepatotoxicity", "nephrotoxicity",
    "pancreatitis", "rhabdomyolysis", "rash", "nausea", "headache", "vomiting"
}

NON_PHARMA_TRIGGERS = [
    r"\b(?:write|generate|debug|fix)\s+(?:code|python|script|javascript|sql|html|css|c\+\+|java)\b",
    r"\b(?:sort|reverse|filter)\s+(?:a\s+)?(?:list|array|string|numbers)\b",
    r"\b(?:who\s+(?:is|was|won)|president\s+of|capital\s+of|weather\s+in|recipe\s+for|bake|movie|song)\b",
    r"\b(?:tell\s+me\s+a\s+(?:joke|story)|write\s+(?:an?\s+)?(?:essay|poem))\b"
]

class ParsedClinicalQuery(BaseModel):
    is_in_domain: bool = True
    out_of_domain_reason: str = ""
    raw_query: str = ""
    primary_drug: str = ""
    resolved_generic: str = ""
    reported_reactions: List[str] = Field(default_factory=list)
    clinical_intent: str = ""
    is_placebo_question: bool = False

PARSE_SYSTEM_PROMPT = """You are the clinical query router and domain guardrail for Vigil AI, a specialized clinical pharmacovigilance and drug safety intelligence system.

TASK:
Analyze user queries which may be:
1. Pure drug names (e.g. "Ozempic", "Dolo 650", "Augmentin", "Paracetamol", "Lipitor 40mg").
2. Complex clinical narratives or patient scenarios (e.g. "a patient taking drug X reported this symptoms but X's sideeffect is not this it could be placebo", "patient taking Ozempic reported pancreatitis, is this real or placebo?").
3. Completely unrelated non-pharmacological topics (e.g. coding, sports, weather, history, recipes).

RULES:
1. STRICT DOMAIN GUARDRAIL:
   - If the query does NOT relate to pharmaceuticals, medications, vaccines, drugs, medical symptoms, clinical safety, side effects, adverse reactions, or pharmacology, set "is_in_domain": false and explain why.
   - Vigil AI strictly refuses non-pharmacological topics.
2. UNIVERSAL DRUG EXTRACTION:
   - Identify the primary drug mentioned. If a brand name, foreign trade name (e.g., "Dolo 650", "Panadol", "Crocin", "Glucophage", "Augmentin"), or combination product is used, extract the brand AND resolve its active generic pharmaceutical ingredient(s) (INN/USAN, e.g. "Paracetamol", "Amoxicillin / Clavulanate", "Metformin").
   - If a hypothetical drug placeholder is used (e.g., "drug X"), set primary_drug to "drug X".
3. ADVERSE EVENT / SYMPTOM EXTRACTION:
   - Extract any specific reported symptoms, adverse events, or toxicities (e.g., "pancreatitis", "rhabdomyolysis", "nausea").
4. CLINICAL INTENT:
   - Summarize the clinician or patient query. Note if the user asks whether a symptom could be placebo, nocebo, or coincidental background incidence.

Return STRICTLY valid JSON with no markdown wrapping or prose:
{
  "is_in_domain": true | false,
  "out_of_domain_reason": "Explanation if false, else empty string",
  "primary_drug": "Identified drug name or empty string",
  "resolved_generic": "Active pharmaceutical ingredient or empty string",
  "reported_reactions": ["list of reported symptoms/reactions"],
  "clinical_intent": "Summary of clinical inquiry",
  "is_placebo_question": true | false
}
"""

async def parse_clinical_query(query: str, api_key: Optional[str] = None) -> ParsedClinicalQuery:
    """
    Universally parse, guardrail, and extract entities from any user query.
    1. Fast path for known drugs and pure single-term inputs.
    2. Fast rejection for blatant non-pharmacological prompts.
    3. LLM semantic extraction for complex clinical narratives, placebo inquiries, and foreign brands.
    """
    clean_q = query.strip()
    if not clean_q:
        return ParsedClinicalQuery(
            is_in_domain=False,
            out_of_domain_reason="Empty query provided. Please provide a medication or adverse event query.",
            raw_query=""
        )

    # 1. Fast heuristic non-pharma check
    lower_q = clean_q.lower()
    for pattern in NON_PHARMA_TRIGGERS:
        if re.search(pattern, lower_q):
            # Check if there is an explicit pharma term overriding it
            if not any(pk in lower_q for pk in PHARMA_CORE_KEYWORDS):
                return ParsedClinicalQuery(
                    is_in_domain=False,
                    out_of_domain_reason=(
                        "Vigil AI is a specialized clinical pharmacovigilance and drug safety intelligence assistant. "
                        "It exclusively evaluates pharmaceuticals, adverse drug reactions, regulatory labels, and clinical pharmacology. "
                        "Non-pharmacological queries are not supported."
                    ),
                    raw_query=clean_q
                )

    # 2. Fast path for single/two-word recognized drug names
    words = clean_q.split()
    if len(words) <= 3 and not any(w in lower_q for w in ["how", "why", "what", "is", "can", "sort", "write", "recipe"]):
        upper_candidate = clean_drug_term(clean_q).upper()
        if upper_candidate in COMMON_DRUG_SYNONYMS:
            synonyms = COMMON_DRUG_SYNONYMS[upper_candidate]
            resolved = synonyms[0] if synonyms else upper_candidate
            return ParsedClinicalQuery(
                is_in_domain=True,
                raw_query=clean_q,
                primary_drug=clean_q,
                resolved_generic=resolved.title(),
                reported_reactions=[],
                clinical_intent=f"Safety surveillance for {clean_q}",
                is_placebo_question=False
            )

    # 3. Intelligent LLM Semantic Extraction (skipped when no real key is available:
    # a dummy-key call can only fail, and just adds a network round-trip of latency)
    resolved_key = (api_key or os.environ.get("GROQ_API_KEY", "")).strip()
    try:
        if not resolved_key:
            raise RuntimeError("No Groq API key available; using heuristic parser")
        from agent.llm import get_chat_model
        from langchain_core.messages import SystemMessage, HumanMessage
        llm = get_chat_model(temperature=0.0, api_key=resolved_key)
        res = await llm.ainvoke([
            SystemMessage(content=PARSE_SYSTEM_PROMPT),
            HumanMessage(content=f"Query: {clean_q}")
        ])
        content = res.content.strip()
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            return ParsedClinicalQuery(
                is_in_domain=data.get("is_in_domain", True),
                out_of_domain_reason=data.get("out_of_domain_reason", ""),
                raw_query=clean_q,
                primary_drug=data.get("primary_drug", clean_q),
                resolved_generic=data.get("resolved_generic", ""),
                reported_reactions=data.get("reported_reactions", []),
                clinical_intent=data.get("clinical_intent", ""),
                is_placebo_question=data.get("is_placebo_question", False)
            )
    except Exception as e:
        # Graceful fallback heuristic if LLM call fails
        pass

    # 4. Fallback Heuristic Parser
    candidates = extract_drug_candidates(clean_q)
    primary = candidates[0] if candidates else clean_q
    is_pharma = any(pk in lower_q for pk in PHARMA_CORE_KEYWORDS) or len(candidates) > 0
    
    if not is_pharma:
        return ParsedClinicalQuery(
            is_in_domain=False,
            out_of_domain_reason=(
                "Vigil AI is dedicated exclusively to pharmacology and drug safety surveillance. "
                "The submitted query does not appear to reference a pharmaceutical product, medication, or medical adverse reaction."
            ),
            raw_query=clean_q
        )

    # Whole-word match only ("real" must not fire on "really", "cereal", "realize")
    is_placebo = bool(re.search(r"\b(?:placebo|nocebo|real)\b", lower_q))

    return ParsedClinicalQuery(
        is_in_domain=True,
        raw_query=clean_q,
        primary_drug=primary,
        resolved_generic=primary,
        reported_reactions=[],
        clinical_intent="Pharmacovigilance evaluation",
        is_placebo_question=is_placebo
    )
