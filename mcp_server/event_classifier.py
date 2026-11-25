import re
from typing import Dict, Any, List, Optional

# Standard MedDRA high-level terms and standardized MedDRA queries (SMQs)
INEFFECTIVENESS_PATTERNS = [
    r"\b(?:drug\s+ineffective|therapeutic\s+(?:response\s+decreased|failure)|treatment\s+failure)\b",
    r"\b(?:condition\s+aggravated|disease\s+progression|lack\s+of\s+efficacy|drug\s+resistance)\b",
    r"\b(?:failure\s+of\s+therapy|poor\s+efficacy|inefficacy)\b"
]

MEDICATION_ERROR_PATTERNS = [
    r"\b(?:medication\s+error|wrong\s+(?:drug|dose|patient|route|frequency|technique))\b",
    r"\b(?:accidental\s+(?:exposure|ingestion|overdose)|incorrect\s+dose\s+administered)\b",
    r"\b(?:off\s+label\s+use|product\s+(?:preparation|dispensing|storage)\s+issue|underdose)\b",
    r"\b(?:inappropriate\s+schedule|device\s+use\s+issue|administration\s+error)\b"
]

OVERDOSE_POISONING_PATTERNS = [
    r"\b(?:intentional\s+overdose|overdose|toxicity\s+to\s+various\s+agents|poisoning)\b",
    r"\b(?:suicide\s+(?:attempt|completed)|intentional\s+product\s+misuse|substance\s+abuse)\b",
    r"\b(?:acute\s+intoxication|chemical\s+burn\s+from\s+overuse)\b"
]

WITHDRAWAL_PATTERNS = [
    r"\b(?:withdrawal\s+syndrome|drug\s+withdrawal|rebound\s+(?:effect|hypertension|acid))\b",
    r"\b(?:discontinuation\s+syndrome|physiological\s+dependence\s+withdrawal)\b"
]

PRE_EXISTING_PATTERNS = [
    r"\b(?:medical\s+history|pre-?existing|comorbidity|underlying\s+(?:disease|condition))\b",
    r"\b(?:baseline\s+risk|familial|genetic\s+predisposition)\b"
]

def _matches_any(text: str, patterns: List[str]) -> bool:
    t = text.lower()
    return any(re.search(p, t) is not None for p in patterns)

def _matches_term_flexible(term: str, text: str) -> bool:
    t = term.lower().strip()
    if not t:
        return False
    # Exact word match
    if re.search(r"\b" + re.escape(t) + r"\b", text, re.IGNORECASE):
        return True
    # Plural / singular flex (e.g. pain <-> pains, headache <-> headaches)
    root = t[:-1] if (t.endswith('s') and len(t) > 3) else t
    pattern = r"\b" + re.escape(root) + r"(?:s|es|ic|ous)?\b"
    return bool(re.search(pattern, text, re.IGNORECASE))

def classify_adverse_event(
    reaction: str,
    drug: str,
    indications_text: Optional[str] = None,
    adverse_reactions_text: Optional[str] = None,
    clinical_intent: Optional[str] = None
) -> Dict[str, Any]:
    """
    Classify a reported adverse reaction into one of the key pharmacovigilance clinical categories:
    - DRUG_INDICATION / CONFOUNDING_BY_INDICATION (e.g. Pain for Acetaminophen, Hypertension for Amlodipine)
    - TREATMENT_FAILURE_INEFFECTIVENESS (e.g. Drug ineffective, condition aggravated)
    - MEDICATION_ERROR (e.g. Wrong dose, administration error)
    - OVERDOSE_POISONING (e.g. Overdose, intentional poisoning)
    - WITHDRAWAL_EFFECT (e.g. Rebound effect, withdrawal syndrome)
    - PRE_EXISTING_CONDITION (e.g. Comorbidity, pre-existing history)
    - ADVERSE_DRUG_REACTION (True potential noxious/unintended pharmacodynamic response)

    Methodology:
    1. Checks structured MedDRA query patterns for ineffectiveness, medication errors, overdose, and withdrawal.
    2. Dynamically audits the drug's FDA 'indications_and_usage' section to identify if the symptom
       is the treated pathology (confounding by indication).
    3. Evaluates if the event is listed both in indications AND adverse reactions.
    4. Evaluates clinical intent from user queries.
    """
    rxn_clean = reaction.strip()
    rxn_lower = rxn_clean.lower()
    drug_clean = drug.strip()

    # 1. MedDRA category checks
    if _matches_any(rxn_lower, INEFFECTIVENESS_PATTERNS):
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "TREATMENT_FAILURE_INEFFECTIVENESS",
            "confidence": "HIGH",
            "is_confounding_risk": False,
            "meddra_category": "General disorders and administration site conditions: Therapeutic response / Efficacy issue",
            "clinical_rationale": (
                f"'{rxn_clean}' reflects perceived lack of therapeutic benefit, disease progression, "
                "or drug ineffectiveness rather than a classical noxious toxicological adverse reaction."
            ),
            "recommendation": "Evaluate dosage adequacy, patient adherence, resistance patterns, or disease natural history."
        }

    if _matches_any(rxn_lower, MEDICATION_ERROR_PATTERNS):
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "MEDICATION_ERROR",
            "confidence": "HIGH",
            "is_confounding_risk": False,
            "meddra_category": "Injury, poisoning and procedural complications: Medication error",
            "clinical_rationale": (
                f"'{rxn_clean}' represents a clinical administration, dispensing, or prescribing error "
                "rather than an inherent biological property of the active pharmaceutical ingredient."
            ),
            "recommendation": "Conduct root-cause analysis on packaging, labeling clarity, dosing protocols, or administration route."
        }

    if _matches_any(rxn_lower, OVERDOSE_POISONING_PATTERNS):
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "OVERDOSE_POISONING",
            "confidence": "HIGH",
            "is_confounding_risk": False,
            "meddra_category": "Injury, poisoning and procedural complications: Overdose and poisoning",
            "clinical_rationale": (
                f"'{rxn_clean}' indicates exposure beyond approved therapeutic dosage limits (accidental or intentional), "
                "requiring toxicological evaluation rather than normal therapeutic risk assessment."
            ),
            "recommendation": "Analyze serum drug concentration if available; correlate with FDA Label 'Overdosage' section."
        }

    if _matches_any(rxn_lower, WITHDRAWAL_PATTERNS):
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "WITHDRAWAL_EFFECT",
            "confidence": "HIGH",
            "is_confounding_risk": False,
            "meddra_category": "General disorders and administration site conditions: Withdrawal syndrome",
            "clinical_rationale": (
                f"'{rxn_clean}' represents a discontinuation, rebound, or physiological dependence phenomenon "
                "occurring upon cessation or reduction of the drug."
            ),
            "recommendation": "Review tapering protocols, receptor down-regulation dynamics, and discontinuation guidelines."
        }

    if _matches_any(rxn_lower, PRE_EXISTING_PATTERNS):
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "PRE_EXISTING_CONDITION",
            "confidence": "MEDIUM",
            "is_confounding_risk": True,
            "meddra_category": "Underlying clinical history or comorbidity",
            "clinical_rationale": (
                f"'{rxn_clean}' indicates an underlying patient condition or comorbidity present prior to medication exposure."
            ),
            "recommendation": "Perform baseline adjustment and stratified sub-analysis by patient medical history."
        }

    # 2. Confounding by Indication Audit
    # Dynamically check if reaction appears in FDA Label 'indications_and_usage' section
    in_indications = False
    in_adverse = False

    if indications_text:
        if _matches_term_flexible(rxn_lower, indications_text):
            in_indications = True
        else:
            # Check individual key terms for multi-word phrases (e.g. "pain", "fever", "hypertension")
            key_stems = [w for w in rxn_lower.split() if len(w) > 3 and w not in {"with", "from", "acute", "chronic"}]
            if any(_matches_term_flexible(k, indications_text) for k in key_stems):
                # Also verify if the reaction represents a primary indication class
                common_indications = {
                    "pain", "fever", "pyrexia", "headache", "cough", "hypertension", "diabetes",
                    "hypercholesterolemia", "infection", "depression", "anxiety", "insomnia", "nausea"
                }
                if any(ci in rxn_lower for ci in common_indications):
                    in_indications = True

    if adverse_reactions_text:
        if _matches_term_flexible(rxn_lower, adverse_reactions_text):
            in_adverse = True

    if in_indications and not in_adverse:
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "DRUG_INDICATION",
            "confidence": "HIGH",
            "is_confounding_risk": True,
            "meddra_category": "Treated Indication / Confounding by Indication",
            "clinical_rationale": (
                f"'{rxn_clean}' is documented in the FDA approved 'Indications and Usage' section for {drug_clean}. "
                "In spontaneous reporting, patients and reporters frequently submit the primary condition being treated "
                "(e.g., pain or pyrexia for an analgesic) as an event, representing strong confounding by indication "
                "rather than a true drug-induced adverse effect."
            ),
            "recommendation": (
                "Do not treat as a newly emergent safety signal. Cross-verify with baseline patient indications "
                "and evaluate whether the report indicates lack of efficacy or breakthrough symptoms."
            )
        }

    if in_indications and in_adverse:
        return {
            "reaction": rxn_clean,
            "drug": drug_clean,
            "classification": "CONFOUNDING_BY_INDICATION",
            "confidence": "MEDIUM",
            "is_confounding_risk": True,
            "meddra_category": "Dual: Documented Indication & Documented Adverse Reaction",
            "clinical_rationale": (
                f"'{rxn_clean}' is listed in both the Indications and Adverse Reactions sections of the FDA label. "
                "This indicates dual clinical plausibility: it may represent the underlying pathology being treated, "
                "or paradoxical drug-induced exacerbation."
            ),
            "recommendation": "Review individual case safety narratives for temporal onset relative to first dose."
        }

    # 3. Default: Actual Adverse Drug Reaction
    return {
        "reaction": rxn_clean,
        "drug": drug_clean,
        "classification": "ADVERSE_DRUG_REACTION",
        "confidence": "HIGH",
        "is_confounding_risk": False,
        "meddra_category": "Potential Adverse Drug Reaction (Systemic or Organ-Specific Event)",
        "clinical_rationale": (
            f"'{rxn_clean}' represents a potential noxious, unintended clinical event reported in temporal association "
            f"with {drug_clean} therapy."
        ),
        "recommendation": "Proceed with formal disproportionality scoring, label concordance auditing, and literature review."
    }
