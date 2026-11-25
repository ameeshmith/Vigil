from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field

class ReactionEvidence(BaseModel):
    reaction: str
    a: int = 0
    b: int = 0
    c: int = 0
    d: int = 0
    total_drug: int = 0
    total_reaction: int = 0
    n_total: int = 0
    prr: float = 0.0
    prr_ci_lower: float = 0.0
    prr_ci_upper: float = 0.0
    ror: float = 0.0
    ror_ci_lower: float = 0.0
    ror_ci_upper: float = 0.0
    chi_square: float = 0.0
    chi_square_pearson: float = 0.0
    chi_square_yates: float = 0.0
    signal_flag: bool = False
    signal_classification: str = "NO_STATISTICAL_SIGNAL"  # STATISTICAL_SIGNAL_DETECTED, NO_STATISTICAL_SIGNAL, INSUFFICIENT_DATA, POTENTIAL_SIGNAL_REQUIRING_FURTHER_INVESTIGATION
    
    # Adverse Event Clinical Categorization
    event_clinical_type: str = "ADVERSE_DRUG_REACTION"  # ADVERSE_DRUG_REACTION, DRUG_INDICATION, CONFOUNDING_BY_INDICATION, TREATMENT_FAILURE_INEFFECTIVENESS, MEDICATION_ERROR, OVERDOSE_POISONING, WITHDRAWAL_EFFECT, PRE_EXISTING_CONDITION
    event_clinical_rationale: str = ""
    is_confounding_risk: bool = False
    
    # FDA Label Verification
    is_in_label: bool = False
    is_explicitly_adverse_reaction: bool = False
    label_status: str = "UNLABELED"  # LABELED_ADVERSE_REACTION, LABELED_BOXED_WARNING, LABELED_WARNING_PRECAUTION, CONTRAINDICATED, DRUG_INTERACTION, INDICATION_USAGE, OVERDOSE_ONLY, UNLABELED
    label_section: Optional[str] = "None"
    exact_fda_document_section: Optional[str] = "None"
    label_snippet: Optional[str] = None
    supporting_text: Optional[str] = None
    classification_of_evidence: Optional[str] = None

    pubmed_articles: List[Dict[str, Any]] = Field(default_factory=list)
    source_urls: List[str] = Field(default_factory=list)

class SignalSummary(BaseModel):
    reaction: str
    prr: float
    ror: float
    chi_square: float = 0.0
    signal_flag: bool
    signal_classification: str = "NO_STATISTICAL_SIGNAL"
    event_clinical_type: str = "ADVERSE_DRUG_REACTION"
    is_in_label: bool
    is_explicitly_adverse_reaction: bool = False
    label_status: str
    exact_fda_document_section: str = "None"
    clinical_note: str

class FinalAssessment(BaseModel):
    # 1. Drug Identification
    drug: str
    is_combination: bool = False
    active_ingredients: List[str] = Field(default_factory=list)
    
    # 2. Investigation Summary
    executive_summary: str
    investigation_summary: str = ""
    
    # 3. Adverse Event Findings Overview
    adverse_event_findings: str = ""
    
    # 4-8. Statistical Findings & Disproportionality
    faers_report_counts: List[Dict[str, Any]] = Field(default_factory=list)
    disproportionality_statistics: List[Dict[str, Any]] = Field(default_factory=list)
    signal_classification_summary: str = ""
    
    # 9-11. Clinical & Regulatory Evidence
    clinical_interpretation: str = ""
    fda_label_verification: str = ""
    pubmed_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    
    # 12-13. Limitations & Recommendations
    limitations_and_uncertainty: str = ""
    recommendations_for_further_investigation: str = ""
    
    # Detailed synthesized text & legacy compatibility fields
    signals: List[SignalSummary] = Field(default_factory=list)
    detailed_findings: str = ""
    clinical_recommendation: str = ""
    limitations: str = ""
    disclaimer: str = (
        "Educational and pharmacovigilance research demonstration only. "
        "Not intended for direct clinical care or individual medical decision making."
    )
    citations: List[str] = Field(default_factory=list)

class TraceEvent(BaseModel):
    node: str
    event_type: str  # "node_start", "node_end", "tool_call", "tool_result", "critic_verdict", "token", "interrupt", "error"
    message: str
    data: Optional[Dict[str, Any]] = None
    timestamp: float = 0.0

class AgentState(BaseModel):
    drug: str
    normalized_drug: str = ""
    is_combination: bool = False
    active_ingredients: List[str] = Field(default_factory=list)
    candidate_reactions: List[Dict[str, Any]] = Field(default_factory=list)
    selected_reactions: List[str] = Field(default_factory=list)
    evidence: Dict[str, ReactionEvidence] = Field(default_factory=dict)
    draft: str = ""
    structured_assessment: Optional[FinalAssessment] = None
    critic_feedback: str = ""
    critic_passes: bool = False
    critic_loop_count: int = 0
    # Max critic passes per drafting round (1 = no rewrites; 2 = one rewrite, ...)
    max_revisions: int = 2
    review_status: str = "pending"  # "pending", "approved", "edited", "investigate_more"
    needs_human_review: bool = False
    human_review_reason: str = ""
    human_review_input: Optional[Dict[str, Any]] = None
    run_id: str = ""
    # NOTE: never add the caller's API key here. State is persisted to SQLite
    # checkpoints and run files; pass it via agent.graph.make_run_config instead.
    events: List[Dict[str, Any]] = Field(default_factory=list)
    clinical_intent: str = ""
    is_placebo_question: bool = False
    reported_reactions: List[str] = Field(default_factory=list)
    error: Optional[str] = None
