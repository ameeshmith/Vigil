import math
from typing import Dict, Any, Optional
from mcp_server.constants import DISCLAIMER, current_iso_timestamp

def compute_disproportionality(
    a: int,
    b: int,
    c: int,
    d: int,
    use_zero_correction: bool = True
) -> Dict[str, Any]:
    """
    Compute rigorous pharmacovigilance disproportionality metrics (PRR, ROR, 95% CIs,
    Pearson Chi-Square, Yates' Chi-Square) and evaluate the Evans et al. (2001) criteria.

    Standard 2x2 Contingency Table:
                     Target Reaction      Other Reactions      Total
    Target Drug            a                    b              a + b
    Other Drugs            c                    d              c + d
    Total                a + c                b + d              N

    Formulas:
    - PRR = [a / (a + b)] / [c / (c + d)]
    - SE(ln(PRR)) = sqrt(1/a - 1/(a+b) + 1/c - 1/(c+d))
    - PRR 95% CI = exp(ln(PRR) ± 1.96 * SE(ln(PRR)))
    
    - ROR = (a * d) / (b * c)
    - SE(ln(ROR)) = sqrt(1/a + 1/b + 1/c + 1/d)
    - ROR 95% CI = exp(ln(ROR) ± 1.96 * SE(ln(ROR)))
    
    - Pearson Chi-Square: chi2 = N * (a*d - b*c)^2 / ((a+b)*(c+d)*(a+c)*(b+d))
    - Yates' Corrected Chi-Square: chi2_yates = N * (|a*d - b*c| - N/2)^2 / ((a+b)*(c+d)*(a+c)*(b+d))
    
    Zero Count Handling (Haldane-Anscombe Correction):
    When any cell (a, b, c, or d) is 0, add 0.5 to all four cells (a+0.5, b+0.5, c+0.5, d+0.5)
    for estimating ratios, variances, and log confidence intervals. This prevents division by zero
    and undefined logarithms while avoiding arbitrary substitution.
    
    Evans Criteria for Signal Detection:
    - PRR >= 2.0
    - a >= 3
    - chi_square >= 4.0 (Pearson Chi-Square >= 4.0; Yates' also verified)
    """
    a = int(a)
    b = int(b)
    c = int(c)
    d = int(d)

    timestamp = current_iso_timestamp()

    # Validate non-negative counts
    if a < 0 or b < 0 or c < 0 or d < 0:
        raise ValueError(f"Contingency table counts must be non-negative: a={a}, b={b}, c={c}, d={d}")

    n_drug = a + b
    n_other = c + d
    n_reaction = a + c
    n_none = b + d
    n_total = a + b + c + d

    # Guard against empty table
    if n_total == 0 or n_drug == 0:
        return {
            "a": a, "b": b, "c": c, "d": d,
            "n_total": n_total,
            "prr": 0.0, "prr_ci_lower": 0.0, "prr_ci_upper": 0.0,
            "ror": 0.0, "ror_ci_lower": 0.0, "ror_ci_upper": 0.0,
            "chi_square": 0.0,
            "chi_square_pearson": 0.0,
            "chi_square_yates": 0.0,
            "signal_flag": False,
            "signal_classification": "INSUFFICIENT_DATA",
            "zero_correction_applied": False,
            "correction_method": "None",
            "criteria_met": {
                "count_threshold": False,
                "prr_threshold": False,
                "chi_square_threshold": False
            },
            "interpretation_caution": (
                "No reports available for this drug or combination. Disproportionality cannot be calculated."
            ),
            "source": "Formula: Evans SJ et al. (2001) Pharmacoepidemiol Drug Saf 10(6):483-6",
            "data_source": "Deterministic Local Python Math",
            "retrieved_at": timestamp,
            "disclaimer": DISCLAIMER
        }

    zero_present = (a == 0 or b == 0 or c == 0 or d == 0)
    zero_corrected = False
    correction_desc = "None"

    # For point estimates & CIs when zeros exist, apply Haldane-Anscombe (+0.5)
    if zero_present and use_zero_correction:
        a_calc = a + 0.5
        b_calc = b + 0.5
        c_calc = c + 0.5
        d_calc = d + 0.5
        zero_corrected = True
        correction_desc = "Haldane-Anscombe (+0.5 added to all cells for point estimates and CI)"
    else:
        a_calc = float(a)
        b_calc = float(b)
        c_calc = float(c)
        d_calc = float(d)

    n_drug_calc = a_calc + b_calc
    n_other_calc = c_calc + d_calc

    # 1. Proportional Reporting Ratio (PRR)
    # PRR = [a / (a + b)] / [c / (c + d)]
    rate_drug = a_calc / n_drug_calc
    rate_other = c_calc / n_other_calc

    if rate_other > 0 and rate_drug > 0:
        prr = rate_drug / rate_other
        # SE(ln(PRR)) = sqrt(1/a - 1/(a+b) + 1/c - 1/(c+d))
        var_prr = (1.0 / a_calc) - (1.0 / n_drug_calc) + (1.0 / c_calc) - (1.0 / n_other_calc)
        se_prr = math.sqrt(max(0.0, var_prr))
        prr_ci_lower = math.exp(math.log(prr) - 1.96 * se_prr)
        prr_ci_upper = math.exp(math.log(prr) + 1.96 * se_prr)
    else:
        prr = 0.0
        prr_ci_lower = 0.0
        prr_ci_upper = 0.0

    # 2. Reporting Odds Ratio (ROR)
    # ROR = (a * d) / (b * c)
    if b_calc > 0 and c_calc > 0 and a_calc > 0 and d_calc > 0:
        ror = (a_calc * d_calc) / (b_calc * c_calc)
        # SE(ln(ROR)) = sqrt(1/a + 1/b + 1/c + 1/d)
        var_ror = (1.0 / a_calc) + (1.0 / b_calc) + (1.0 / c_calc) + (1.0 / d_calc)
        se_ror = math.sqrt(var_ror)
        ror_ci_lower = math.exp(math.log(ror) - 1.96 * se_ror)
        ror_ci_upper = math.exp(math.log(ror) + 1.96 * se_ror)
    else:
        ror = 0.0
        ror_ci_lower = 0.0
        ror_ci_upper = 0.0

    # 3. Pearson Chi-Square and Yates' Continuity Corrected Chi-Square
    # Uses actual observed integer counts
    denom = float(n_drug) * float(n_other) * float(n_reaction) * float(n_none)
    if denom > 0:
        ad_bc = abs(a * d - b * c)
        chi_square_pearson = (float(n_total) * (ad_bc ** 2)) / denom

        # Yates' continuity correction
        yates_diff = max(0.0, ad_bc - (n_total / 2.0))
        chi_square_yates = (float(n_total) * (yates_diff ** 2)) / denom
    else:
        chi_square_pearson = 0.0
        chi_square_yates = 0.0

    # Primary Chi-Square reported is Pearson (with Yates' explicitly tracked)
    chi_square_primary = chi_square_pearson

    # 4. Evans Criteria Evaluation:
    # - a >= 3
    # - PRR >= 2.0
    # - chi_square >= 4.0
    count_ok = bool(a >= 3)
    prr_ok = bool(prr >= 2.0)
    chi_ok = bool(chi_square_primary >= 4.0)
    signal_flag = count_ok and prr_ok and chi_ok

    # 5. Signal Classification
    if a < 3:
        signal_classification = "INSUFFICIENT_DATA"
    elif signal_flag:
        signal_classification = "STATISTICAL_SIGNAL_DETECTED"
    elif prr >= 2.0 and a >= 3 and chi_square_primary < 4.0:
        signal_classification = "POTENTIAL_SIGNAL_REQUIRING_FURTHER_INVESTIGATION"
    elif ror_ci_lower > 1.0 and a >= 3:
        signal_classification = "POTENTIAL_SIGNAL_REQUIRING_FURTHER_INVESTIGATION"
    else:
        signal_classification = "NO_STATISTICAL_SIGNAL"

    interpretation_caution = (
        "Statistical disproportionality (PRR/ROR) indicates elevated reporting in spontaneous data "
        "relative to other medications, but does NOT establish clinical or biological causation. "
        "Conversely, absence of a statistical signal does not prove safety, especially for newly marketed drugs."
    )

    return {
        "a": a,
        "b": b,
        "c": c,
        "d": d,
        "n_total": n_total,
        "prr": round(prr, 3),
        "prr_ci_lower": round(prr_ci_lower, 3),
        "prr_ci_upper": round(prr_ci_upper, 3),
        "ror": round(ror, 3),
        "ror_ci_lower": round(ror_ci_lower, 3),
        "ror_ci_upper": round(ror_ci_upper, 3),
        "chi_square": round(chi_square_primary, 3),
        "chi_square_pearson": round(chi_square_pearson, 3),
        "chi_square_yates": round(chi_square_yates, 3),
        "signal_flag": signal_flag,
        "signal_classification": signal_classification,
        "zero_correction_applied": zero_corrected,
        "correction_method": correction_desc,
        "criteria_met": {
            "count_threshold": count_ok,
            "prr_threshold": prr_ok,
            "chi_square_threshold": chi_ok
        },
        "interpretation_caution": interpretation_caution,
        "source": "Evans SJ et al. (2001) Pharmacoepidemiol Drug Saf 10(6):483-6",
        "data_source": "Deterministic Local Python Math",
        "retrieved_at": timestamp,
        "disclaimer": DISCLAIMER
    }
