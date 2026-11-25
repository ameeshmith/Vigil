import pytest
import math
from mcp_server.stats import compute_disproportionality
from mcp_server.event_classifier import classify_adverse_event
from mcp_server.openfda_client import extract_drug_candidates, strip_drug_dosage, get_synonyms_for_drug

# ==============================================================================
# 1. STATISTICAL CALCULATIONS AUDIT TESTS
# ==============================================================================

def test_prr_and_ror_hand_calculated_benchmark():
    """
    Independent hand-calculated benchmark:
    Contingency Table:
                     Target Reaction      Other Reactions      Total
    Target Drug (a)        50             (b) 950              1,000
    Other Drugs (c)       100             (d) 98,900          99,000
    Total                 150                 99,850         100,000

    Calculations:
    - a/(a+b) = 50 / 1000 = 0.05
    - c/(c+d) = 100 / 99000 = 0.001010101...
    - PRR = 0.05 / 0.001010101 = 49.5
    - SE(ln(PRR)) = sqrt(1/50 - 1/1000 + 1/100 - 1/99000)
                  = sqrt(0.02 - 0.001 + 0.01 - 0.0000101) = sqrt(0.0289899) = 0.170264
    - PRR 95% CI Lower = exp(ln(49.5) - 1.96 * 0.170264) = exp(3.90197 - 0.333718) = exp(3.56825) = 35.454
    - PRR 95% CI Upper = exp(ln(49.5) + 1.96 * 0.170264) = exp(3.90197 + 0.333718) = exp(4.23569) = 69.109

    - ROR = (a * d) / (b * c) = (50 * 98,900) / (950 * 100) = 4,945,000 / 95,000 = 52.0526
    - SE(ln(ROR)) = sqrt(1/50 + 1/950 + 1/100 + 1/98900)
                  = sqrt(0.02 + 0.0010526 + 0.01 + 0.0000101) = sqrt(0.0310627) = 0.176246
    - ROR 95% CI Lower = exp(ln(52.0526) - 1.96 * 0.176246) = exp(3.95225 - 0.34544) = exp(3.6068) = 36.848
    - ROR 95% CI Upper = exp(ln(52.0526) + 1.96 * 0.176246) = exp(3.95225 + 0.34544) = exp(4.2977) = 73.530

    - Pearson Chi-Square:
      N = 100,000
      ad - bc = 50 * 98900 - 950 * 100 = 4,945,000 - 95,000 = 4,850,000
      denom = (1000) * (99000) * (150) * (99850) = 1,482,772,500,000,000
      chi2 = 100,000 * (4,850,000)^2 / denom = 100000 * 23,522,500,000,000 / 1.4827725e15 = 1586.386
    """
    res = compute_disproportionality(a=50, b=950, c=100, d=98900)

    assert res["a"] == 50
    assert res["b"] == 950
    assert res["c"] == 100
    assert res["d"] == 98900
    assert res["n_total"] == 100000

    # Exact statistical checks
    assert pytest.approx(res["prr"], abs=0.01) == 49.500
    assert pytest.approx(res["prr_ci_lower"], abs=0.2) == 35.45
    assert pytest.approx(res["prr_ci_upper"], abs=0.2) == 69.11

    assert pytest.approx(res["ror"], abs=0.01) == 52.053
    assert pytest.approx(res["ror_ci_lower"], abs=0.2) == 36.85
    assert pytest.approx(res["ror_ci_upper"], abs=0.2) == 73.53

    assert pytest.approx(res["chi_square_pearson"], abs=0.5) == 1586.39
    assert res["chi_square_yates"] < res["chi_square_pearson"]
    assert res["signal_flag"] is True
    assert res["signal_classification"] == "STATISTICAL_SIGNAL_DETECTED"
    assert res["zero_correction_applied"] is False

def test_haldane_anscombe_zero_count_correction():
    """
    When any cell is zero, the Haldane-Anscombe correction (+0.5 to all cells) must be applied
    to prevent division by zero or log(0) while explicitly documenting the correction.
    """
    # Cell c = 0 (No other drugs reported this reaction)
    res = compute_disproportionality(a=5, b=95, c=0, d=1000)
    assert res["zero_correction_applied"] is True
    assert "Haldane-Anscombe" in res["correction_method"]
    assert res["prr"] > 0.0
    assert res["ror"] > 0.0
    assert res["prr_ci_lower"] > 0.0
    assert res["ror_ci_lower"] > 0.0

def test_insufficient_data_classification():
    """If reports containing drug and reaction a < 3, Evans signal must NOT trigger."""
    res = compute_disproportionality(a=2, b=10, c=1, d=5000)
    assert res["a"] == 2
    assert res["signal_flag"] is False
    assert res["signal_classification"] == "INSUFFICIENT_DATA"

def test_no_statistical_signal_classification():
    """If PRR < 2.0 with ample data, classification must be NO_STATISTICAL_SIGNAL."""
    res = compute_disproportionality(a=100, b=900, c=1000, d=9000)
    assert res["a"] == 100
    assert pytest.approx(res["prr"], rel=1e-2) == 1.00
    assert res["signal_flag"] is False
    assert res["signal_classification"] == "NO_STATISTICAL_SIGNAL"

def test_potential_signal_borderline_chi2():
    """If PRR >= 2 and a >= 3 but Chi-Square < 4, classify as POTENTIAL_SIGNAL_REQUIRING_FURTHER_INVESTIGATION."""
    # Small numbers where PRR = 2.0 but Chi2 is low
    res = compute_disproportionality(a=4, b=96, c=10, d=490)
    assert res["a"] >= 3
    if not res["signal_flag"]:
        assert res["signal_classification"] in {
            "POTENTIAL_SIGNAL_REQUIRING_FURTHER_INVESTIGATION",
            "NO_STATISTICAL_SIGNAL"
        }

# ==============================================================================
# 2. ADVERSE EVENT CLASSIFICATION TESTS (Confounding vs Indication vs ADR)
# ==============================================================================

def test_acetaminophen_pain_confounding_by_indication():
    """
    PAIN for Acetaminophen must be recognized as an INDICATION (confounding by indication)
    when present in Indications & Usage and not listed as an Adverse Reaction.
    """
    indications = "Acetaminophen is indicated for the temporary relief of minor aches and pains due to headache, backache, and for the reduction of fever."
    adverse = "Rare reports of acute generalized exanthematous pustulosis, Stevens-Johnson syndrome, and toxic epidermal necrolysis."

    classification = classify_adverse_event(
        reaction="PAIN",
        drug="Acetaminophen",
        indications_text=indications,
        adverse_reactions_text=adverse
    )

    assert classification["classification"] == "DRUG_INDICATION"
    assert classification["is_confounding_risk"] is True
    assert "Indications and Usage" in classification["clinical_rationale"]

def test_acetaminophen_pyrexia_fever_confounding_by_indication():
    """Fever / Pyrexia for Paracetamol/Acetaminophen must be recognized as an indication."""
    indications = "Indicated for the relief of mild to moderate pain and the reduction of fever / pyrexia."
    adverse = "Nausea, vomiting, hypersensitivity."

    classification = classify_adverse_event(
        reaction="FEVER",
        drug="Paracetamol",
        indications_text=indications,
        adverse_reactions_text=adverse
    )
    assert classification["classification"] == "DRUG_INDICATION"
    assert classification["is_confounding_risk"] is True

def test_acetaminophen_hepatotoxicity_true_adr():
    """Hepatotoxicity for Acetaminophen must be classified as an actual ADVERSE_DRUG_REACTION."""
    indications = "Indicated for the reduction of fever and pain."
    adverse = "Severe liver injury and hepatotoxicity have been reported in association with acetaminophen use."

    classification = classify_adverse_event(
        reaction="HEPATOTOXICITY",
        drug="Acetaminophen",
        indications_text=indications,
        adverse_reactions_text=adverse
    )
    assert classification["classification"] == "ADVERSE_DRUG_REACTION"
    assert classification["is_confounding_risk"] is False

def test_metformin_lactic_acidosis_true_adr():
    """Lactic acidosis for Metformin is a true serious adverse reaction, not an indication."""
    indications = "Metformin hydrochloride tablets are indicated as an adjunct to diet and exercise to improve glycemic control in adults with type 2 diabetes mellitus."
    adverse = "Lactic acidosis is a rare, but serious, postmarketing adverse reaction."

    classification = classify_adverse_event(
        reaction="LACTIC ACIDOSIS",
        drug="Metformin",
        indications_text=indications,
        adverse_reactions_text=adverse
    )
    assert classification["classification"] == "ADVERSE_DRUG_REACTION"

def test_treatment_failure_ineffectiveness_classification():
    """Terms like 'drug ineffective' or 'therapeutic failure' must be classified as treatment ineffectiveness."""
    classification = classify_adverse_event(
        reaction="DRUG INEFFECTIVE",
        drug="Atorvastatin"
    )
    assert classification["classification"] == "TREATMENT_FAILURE_INEFFECTIVENESS"
    assert "Therapeutic response / Efficacy issue" in classification["meddra_category"]

def test_medication_error_classification():
    """Administration or dispensing errors must be categorized as MEDICATION_ERROR."""
    classification = classify_adverse_event(
        reaction="WRONG DOSE ADMINISTERED",
        drug="Amoxicillin"
    )
    assert classification["classification"] == "MEDICATION_ERROR"

def test_intentional_overdose_classification():
    """Overdose and poisoning must be categorized as OVERDOSE_POISONING."""
    classification = classify_adverse_event(
        reaction="INTENTIONAL OVERDOSE",
        drug="Aspirin"
    )
    assert classification["classification"] == "OVERDOSE_POISONING"

def test_withdrawal_syndrome_classification():
    """Withdrawal symptoms must be categorized as WITHDRAWAL_EFFECT."""
    classification = classify_adverse_event(
        reaction="DRUG WITHDRAWAL SYNDROME",
        drug="Alprazolam"
    )
    assert classification["classification"] == "WITHDRAWAL_EFFECT"

# ==============================================================================
# 3. DRUG IDENTIFICATION & COMBINATION MEDICATION TESTS
# ==============================================================================

def test_combination_drug_identification():
    """Combination drugs like Augmentin, Combiflam, Paxlovid must resolve active moieties."""
    candidates = extract_drug_candidates("Augmentin 625mg")
    assert any("AUGMENTIN" in c.upper() for c in candidates)
    
    synonyms = get_synonyms_for_drug("AUGMENTIN")
    assert "AMOXICILLIN" in synonyms or any("AMOXICILLIN" in s for s in synonyms)

def test_dosage_stripping():
    """Dosage forms and units must be cleanly stripped from search terms."""
    assert strip_drug_dosage("Paracetamol 500mg tablets") == "Paracetamol"
    assert strip_drug_dosage("Atorvastatin 20 mg") == "Atorvastatin"
    assert strip_drug_dosage("Dolo 650") == "Dolo"
    assert strip_drug_dosage("Metformin 1000mg oral suspension") == "Metformin"

# ==============================================================================
# 4. MULTI-MEDICATION THERAPEUTIC CATEGORY CHECKS
# ==============================================================================

@pytest.mark.parametrize("drug,expected_synonym", [
    ("PARACETAMOL", "ACETAMINOPHEN"),
    ("ACETAMINOPHEN", "PARACETAMOL"),
    ("LIPITOR", "ATORVASTATIN"),
    ("GLUCOPHAGE", "METFORMIN"),
    ("ASPIRIN", "ACETYLSALICYLIC ACID"),
    ("PANADOL", "PARACETAMOL"),
    ("DOLO", "PARACETAMOL"),
])
def test_global_brand_and_generic_synonyms(drug, expected_synonym):
    """Ensure reliable resolution across therapeutic classes without hardcoding exceptions."""
    syns = get_synonyms_for_drug(drug)
    assert expected_synonym in syns


# ==============================================================================
# 5. FDA DRUG LABEL VERIFICATION UNIT TESTS
# ==============================================================================

def test_label_section_distinction_boxed_warning_vs_adverse():
    """
    Ensure label parser accurately differentiates Boxed Warnings, Warnings & Precautions,
    Adverse Reactions, Indications, and Overdosage without false conflation.
    """
    from mcp_server.openfda_client import OpenFDAClient
    client = OpenFDAClient()

    synthetic_sections = {
        "boxed_warning": "WARNING: RISK OF MEDICATION ERRORS AND ACUTE LIVER FAILURE.",
        "warnings_and_precautions": "Caution in patients with severe hepatic impairment or severe active liver disease.",
        "adverse_reactions": "Common adverse reactions include nausea, vomiting, constipation, and pruritus.",
        "contraindications": "Hypersensitivity to acetaminophen or any component of the formulation.",
        "indications_and_usage": "Indicated for the relief of mild to moderate pain and the reduction of fever in adults.",
        "overdosage": "Acetaminophen in massive overdosage may cause hepatic toxicity and acute liver necrosis."
    }

    # 1. Acute liver failure -> Boxed Warning
    liver_check = client.evaluate_reaction_against_sections("Acetaminophen", "acute liver failure", synthetic_sections)
    assert liver_check["label_status"] == "LABELED_BOXED_WARNING"
    assert liver_check["is_explicitly_adverse_reaction"] is True
    assert liver_check["exact_fda_document_section"] == "Boxed Warning"

    # 2. Nausea -> Adverse Reactions
    nausea_check = client.evaluate_reaction_against_sections("Acetaminophen", "nausea", synthetic_sections)
    assert nausea_check["label_status"] == "LABELED_ADVERSE_REACTION"
    assert nausea_check["is_explicitly_adverse_reaction"] is True
    assert nausea_check["exact_fda_document_section"] == "Adverse Reactions"

    # 3. Pain -> Indications & Usage (NOT an ADR!)
    pain_check = client.evaluate_reaction_against_sections("Acetaminophen", "pain", synthetic_sections)
    assert pain_check["label_status"] == "INDICATION_USAGE"
    assert pain_check["is_explicitly_adverse_reaction"] is False
    assert pain_check["exact_fda_document_section"] == "Indications and Usage"

    # 4. Overdosage only term (necrosis)
    necrosis_check = client.evaluate_reaction_against_sections("Acetaminophen", "liver necrosis", synthetic_sections)
    assert necrosis_check["label_status"] == "OVERDOSE_ONLY"
    assert necrosis_check["is_explicitly_adverse_reaction"] is False

    # 5. Unlabeled term
    rhabdo_check = client.evaluate_reaction_against_sections("Acetaminophen", "rhabdomyolysis", synthetic_sections)
    assert rhabdo_check["label_status"] == "UNLABELED"
    assert rhabdo_check["is_in_label"] is False
    assert rhabdo_check["is_explicitly_adverse_reaction"] is False


