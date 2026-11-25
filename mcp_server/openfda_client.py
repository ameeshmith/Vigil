import asyncio
import httpx
import re
import urllib.parse
from typing import Dict, Any, List, Optional, Tuple
from mcp_server.cache import TTLCache, TokenBucketRateLimiter
from mcp_server.constants import DISCLAIMER, current_iso_timestamp

OPENFDA_EVENT_URL = "https://api.fda.gov/drug/event.json"
OPENFDA_LABEL_URL = "https://api.fda.gov/drug/label.json"

STOPWORDS_PAREN = {
    "the us name", "us name", "uk name", "inn", "usan", "brand name", "generic name",
    "the generic name", "the brand name", "brand", "generic", "trade name", "us", "uk",
    "the uk name", "the international name", "international name", "active ingredient"
}

COMMON_DRUG_SYNONYMS = {
    "PARACETAMOL": ["ACETAMINOPHEN", "TYLENOL", "APAP", "PANADOL"],
    "ACETAMINOPHEN": ["PARACETAMOL", "TYLENOL", "APAP", "PANADOL"],
    "TYLENOL": ["ACETAMINOPHEN", "PARACETAMOL", "APAP"],
    "PANADOL": ["PARACETAMOL", "ACETAMINOPHEN"],
    "ALBUTEROL": ["SALBUTAMOL", "VENTOLIN"],
    "SALBUTAMOL": ["ALBUTEROL", "VENTOLIN"],
    "VENTOLIN": ["ALBUTEROL", "SALBUTAMOL"],
    "MEPERIDINE": ["PETHIDINE", "DEMEROL"],
    "PETHIDINE": ["MEPERIDINE", "DEMEROL"],
    "RIFAMPIN": ["RIFAMPICIN", "RIFADIN"],
    "RIFAMPICIN": ["RIFAMPIN", "RIFADIN"],
    "FUROSEMIDE": ["FRUSEMIDE", "LASIX"],
    "FRUSEMIDE": ["FUROSEMIDE", "LASIX"],
    "ASPIRIN": ["ACETYLSALICYLIC ACID", "ASA"],
    "ACETYLSALICYLIC ACID": ["ASPIRIN", "ASA"],
    "OZEMPIC": ["SEMAGLUTIDE", "WEGOVY", "RYBELSUS"],
    "SEMAGLUTIDE": ["OZEMPIC", "WEGOVY", "RYBELSUS"],
    "WEGOVY": ["SEMAGLUTIDE", "OZEMPIC"],
    "MOUNJARO": ["TIRZEPATIDE", "ZEPBOUND"],
    "TIRZEPATIDE": ["MOUNJARO", "ZEPBOUND"],
    "ZEPBOUND": ["TIRZEPATIDE", "MOUNJARO"],
    "LIPITOR": ["ATORVASTATIN"],
    "ATORVASTATIN": ["LIPITOR"],
    "CRESTOR": ["ROSUVASTATIN"],
    "ROSUVASTATIN": ["CRESTOR"],
    "VIAGRA": ["SILDENAFIL", "REVATIO"],
    "SILDENAFIL": ["VIAGRA", "REVATIO"],
    "HUMIRA": ["ADALIMUMAB"],
    "ADALIMUMAB": ["HUMIRA"],
    "KEYTRUDA": ["PEMBROLIZUMAB"],
    "PEMBROLIZUMAB": ["KEYTRUDA"],
    "DOLO": ["PARACETAMOL", "ACETAMINOPHEN"],
    "CROCIN": ["PARACETAMOL", "ACETAMINOPHEN"],
    "COMBIFLAM": ["IBUPROFEN", "PARACETAMOL", "ACETAMINOPHEN"],
    "AUGMENTIN": ["AMOXICILLIN", "CLAVULANATE", "AMOXICILLIN AND CLAVULANATE POTASSIUM"],
    "GLUCOPHAGE": ["METFORMIN"],
    "METFORMIN": ["GLUCOPHAGE"],
    "XANAX": ["ALPRAZOLAM"],
    "ALPRAZOLAM": ["XANAX"],
    "PROZAC": ["FLUOXETINE"],
    "FLUOXETINE": ["PROZAC"],
    "ZOLOFT": ["SERTRALINE"],
    "SERTRALINE": ["ZOLOFT"],
    "NEXIUM": ["ESOMEPRAZOLE"],
    "ESOMEPRAZOLE": ["NEXIUM"],
    "PRILOSEC": ["OMEPRAZOLE"],
    "OMEPRAZOLE": ["PRILOSEC"],
    "PLAVIX": ["CLOPIDOGREL"],
    "CLOPIDOGREL": ["PLAVIX"],
    "NORVASC": ["AMLODIPINE"],
    "AMLODIPINE": ["NORVASC"],
    "COZAAR": ["LOSARTAN"],
    "LOSARTAN": ["COZAAR"],
    "JANUVIA": ["SITAGLIPTIN"],
    "SITAGLIPTIN": ["JANUVIA"],
    "ELIQUIS": ["APIXABAN"],
    "APIXABAN": ["ELIQUIS"],
    "XARELTO": ["RIVAROXABAN"],
    "RIVAROXABAN": ["XARELTO"],
    "PAXLOVID": ["NIRMATRELVIR", "RITONAVIR"],
    "DAFALGAN": ["PARACETAMOL", "ACETAMINOPHEN"],
    "DOLIPRANE": ["PARACETAMOL", "ACETAMINOPHEN"],
}


def strip_drug_dosage(name: str) -> str:
    """Remove dosage numbers, strengths, and formulation words."""
    cleaned = re.sub(
        r'(?i)\b\d+(?:\.\d+)?\s*(?:mg|mcg|ml|g|tab|tabs|tablet|tablets|cap|caps|capsule|capsules|oral|iv|im|suspension|solution|syrup)?\b',
        '',
        name
    )
    cleaned = re.sub(
        r'(?i)\b(?:tab|tabs|tablet|tablets|cap|caps|capsule|capsules|oral|injection|injectable|suspension|solution|syrup)\b',
        '',
        cleaned
    )
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned if cleaned else name.strip()


def clean_drug_term(t: str) -> str:
    """Remove outer quotes, brackets, and trailing punctuation."""
    t = re.sub(r'^[\'"\s\(\)\[\]]+|[\'"\s\(\)\[\]\.,;:!?]+$', '', t)
    return strip_drug_dosage(t).strip()


def extract_drug_candidates(raw_name: str) -> List[str]:
    """
    Extract clean candidate drug search terms from user/LLM input.
    Handles parenthetical qualifiers (e.g. 'acetaminophen (the US name)' -> 'acetaminophen'),
    synonyms in parentheses (e.g. 'paracetamol (acetaminophen)'), and dosage forms.
    """
    raw = raw_name.strip()
    if not raw:
        return []

    candidates: List[str] = []
    parenthetical_matches = re.findall(r'\((.*?)\)', raw)
    outer_text = re.sub(r'\(.*?\)', '', raw).strip()

    clean_outer = clean_drug_term(outer_text)
    if clean_outer:
        candidates.append(clean_outer)

    for inner in parenthetical_matches:
        inner_clean = inner.strip().lower()
        if inner_clean in STOPWORDS_PAREN:
            continue
        inner_sub = re.sub(
            r'(?i)^(?:the\s+)?(?:us\s+name|uk\s+name|brand(?:\s+name)?|generic(?:\s+name)?|aka|also\s+known\s+as|inn|usan)\s*[:=-]?\s*',
            '',
            inner
        ).strip()
        cleaned_inner = clean_drug_term(inner_sub)
        if cleaned_inner and cleaned_inner.lower() not in STOPWORDS_PAREN:
            if cleaned_inner not in candidates:
                candidates.append(cleaned_inner)

    if not candidates:
        cleaned_raw = clean_drug_term(raw)
        if cleaned_raw:
            candidates.append(cleaned_raw)

    return candidates


def get_synonyms_for_drug(drug: str) -> List[str]:
    """Look up established USAN/INN and brand synonyms for a drug name."""
    key = drug.strip().upper()
    return COMMON_DRUG_SYNONYMS.get(key, [])


class OpenFDAClient:
    def __init__(self, timeout: float = 10.0, max_retries: int = 2, cache_ttl: float = 300.0):
        self.timeout = timeout
        self.max_retries = max_retries
        self._cached_total_faers: Optional[int] = None
        self.cache = TTLCache(default_ttl=cache_ttl)
        self.rate_limiter = TokenBucketRateLimiter(rate=10.0, capacity=15.0)
        self._client: Optional[httpx.AsyncClient] = None
        self._client_lock = asyncio.Lock()

    async def get_http_client(self) -> httpx.AsyncClient:
        """Get or lazily initialize shared httpx client with connection pooling."""
        async with self._client_lock:
            if self._client is None or self._client.is_closed:
                limits = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0)
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout, connect=5.0),
                    limits=limits,
                    follow_redirects=True
                )
            return self._client

    async def close(self):
        """Close shared HTTP client."""
        async with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                await self._client.aclose()
                self._client = None

    async def _fetch_with_backoff(self, url: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any], str]:
        """Fetch JSON from openFDA with caching, rate-limiting, and backoff on 429s/transient errors."""
        headers = {"User-Agent": "VigilAI/1.0 (Drug Safety Research Demo)"}
        full_url = url
        if params:
            query_string = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
            full_url = f"{url}?{query_string}"

        cache_key = f"openfda:{full_url}"
        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached[0], cached[1], cached[2]

        await self.rate_limiter.wait_for_token(1.0)

        delay = 0.5
        client = await self.get_http_client()
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.get(url, params=params, headers=headers)
                if response.status_code == 200:
                    res_json = response.json()
                    res_url = str(response.url)
                    await self.cache.set(cache_key, (200, res_json, res_url))
                    return 200, res_json, res_url
                elif response.status_code == 404:
                    res_json = {"error": "Not found in openFDA", "results": []}
                    res_url = str(response.url)
                    await self.cache.set(cache_key, (404, res_json, res_url), ttl=60.0)
                    return 404, res_json, res_url
                elif response.status_code == 429:
                    if attempt < self.max_retries:
                        await asyncio.sleep(delay)
                        delay *= 2.0
                        continue
                    return 429, {"error": "Rate limit exceeded (429)", "results": []}, str(response.url)
                else:
                    if attempt < self.max_retries and response.status_code >= 500:
                        await asyncio.sleep(delay)
                        delay *= 2.0
                        continue
                    return response.status_code, {"error": f"HTTP {response.status_code}", "detail": response.text[:200]}, str(response.url)
            except (httpx.TimeoutException, httpx.RequestError) as ex:
                if attempt < self.max_retries:
                    await asyncio.sleep(delay)
                    delay *= 2.0
                    continue
                return 500, {"error": f"Request failed: {str(ex)}"}, full_url
        return 500, {"error": "Max retries exceeded"}, full_url

    async def get_total_faers_count(self) -> Tuple[int, str]:
        """Get the total number of FAERS adverse event reports recorded in openFDA."""
        if self._cached_total_faers is not None and self._cached_total_faers > 0:
            return self._cached_total_faers, f"{OPENFDA_EVENT_URL}?search=_exists_:safetyreportid"

        status, data, url = await self._fetch_with_backoff(OPENFDA_EVENT_URL, {"search": "_exists_:safetyreportid", "limit": 1})
        if status == 200 and "meta" in data and "results" in data["meta"]:
            total = data["meta"]["results"].get("total", 0)
            self._cached_total_faers = total
            return total, url
        # Fallback approximate total if query fails
        return 20000000, url

    async def search_faers_reactions(self, drug: str, limit: int = 15) -> Dict[str, Any]:
        """
        Retrieve top MedDRA reaction terms and counts for a drug.
        Tries generic_name, brand_name, and medicinalproduct across raw, sanitized,
        and established INN/USAN synonym variants.
        """
        timestamp = current_iso_timestamp()
        candidates = extract_drug_candidates(drug)
        if not candidates:
            candidates = [drug.strip().upper()]

        # Build candidate trial list: primary candidates first, followed by synonyms
        trial_terms = list(candidates)
        for c in candidates:
            syns = get_synonyms_for_drug(c)
            for s in syns:
                if s not in trial_terms:
                    trial_terms.append(s)

        last_url = ""
        matched_drug = None
        matched_field = None
        reactions = []

        for term in trial_terms:
            clean_raw = term.strip().upper()
            clean_stripped = strip_drug_dosage(clean_raw).upper()

            term_variants = [clean_raw]
            if clean_stripped and clean_stripped != clean_raw:
                term_variants.append(clean_stripped)

            queries = []
            for d in term_variants:
                queries.extend([
                    f'patient.drug.openfda.generic_name:"{d}"',
                    f'patient.drug.openfda.brand_name:"{d}"',
                    f'patient.drug.medicinalproduct:"{d}"'
                ])

            for query in queries:
                params = {
                    "search": query,
                    "count": "patient.reaction.reactionmeddrapt.exact"
                }
                status, data, url = await self._fetch_with_backoff(OPENFDA_EVENT_URL, params)
                last_url = url
                if status == 200 and "results" in data and len(data["results"]) > 0:
                    raw_results = data["results"][:limit]
                    reactions = [{"reaction": item.get("term"), "count": item.get("count")} for item in raw_results]
                    matched_drug = term
                    matched_field = query.split(":")[0]
                    break
            if reactions:
                break

        if reactions:
            return {
                "drug": drug,
                "matched_drug": matched_drug,
                "matched_field": matched_field,
                "count_reactions": len(reactions),
                "reactions": reactions,
                "source_url": last_url,
                "data_source": "openFDA FAERS event.json",
                "retrieved_at": timestamp,
                "status": "success",
                "disclaimer": DISCLAIMER
            }

        return {
            "drug": drug,
            "matched_drug": None,
            "matched_field": None,
            "count_reactions": 0,
            "reactions": [],
            "source_url": last_url,
            "data_source": "openFDA FAERS event.json",
            "retrieved_at": timestamp,
            "status": "no_data_found",
            "disclaimer": DISCLAIMER
        }

    async def get_faers_totals(self, drug: str, reaction: str) -> Dict[str, Any]:
        """
        Fetch contingency counts (a, b, c, d) for a specific drug and reaction pair.
        a = reports with target drug AND target reaction
        b = reports with target drug WITHOUT target reaction (total_drug - a)
        c = reports with target reaction WITHOUT target drug (total_reaction - a)
        d = reports with neither (total_faers - a - b - c)
        """
        timestamp = current_iso_timestamp()
        candidates = extract_drug_candidates(drug)
        if not candidates:
            candidates = [drug.strip().upper()]

        trial_terms = list(candidates)
        for c in candidates:
            syns = get_synonyms_for_drug(c)
            for s in syns:
                if s not in trial_terms:
                    trial_terms.append(s)

        clean_rxn = reaction.strip().upper()

        total_faers, faers_url = await self.get_total_faers_count()
        source_urls = [faers_url]

        total_drug = 0
        winning_query = f'patient.drug.openfda.generic_name:"{trial_terms[0].upper()}"'
        matched_drug = trial_terms[0]

        for term in trial_terms:
            clean_term = term.strip().upper()
            clean_stripped = strip_drug_dosage(clean_term).upper()
            variants = [clean_term]
            if clean_stripped and clean_stripped != clean_term:
                variants.append(clean_stripped)

            for dt in variants:
                for field in ("openfda.generic_name", "openfda.brand_name", "medicinalproduct"):
                    trial_q = f'patient.drug.{field}:"{dt}"'
                    status, data, url_drug = await self._fetch_with_backoff(OPENFDA_EVENT_URL, {"search": trial_q, "limit": 1})
                    if status == 200 and "meta" in data and "results" in data["meta"]:
                        cnt = data["meta"]["results"].get("total", 0)
                        if cnt > total_drug:
                            total_drug = cnt
                            winning_query = trial_q
                            matched_drug = term
                            source_urls.append(url_drug)
                            break
                if total_drug > 0:
                    break
            if total_drug > 0:
                break

        drug_query = winning_query

        # 2. Total reaction reports across all drugs
        rxn_query = f'patient.reaction.reactionmeddrapt.exact:"{clean_rxn}"'
        status, data, url_rxn = await self._fetch_with_backoff(OPENFDA_EVENT_URL, {"search": rxn_query, "limit": 1})
        source_urls.append(url_rxn)
        total_reaction = 0
        if status == 200 and "meta" in data and "results" in data["meta"]:
            total_reaction = data["meta"]["results"].get("total", 0)

        # 3. Reports with both drug and reaction (a)
        both_query = f"({drug_query}) AND ({rxn_query})"
        status, data, url_both = await self._fetch_with_backoff(OPENFDA_EVENT_URL, {"search": both_query, "limit": 1})
        source_urls.append(url_both)
        a = 0
        if status == 200 and "meta" in data and "results" in data["meta"]:
            a = data["meta"]["results"].get("total", 0)

        # Contingency calculation
        b = max(0, total_drug - a)
        c = max(0, total_reaction - a)
        d = max(0, total_faers - (a + b + c))

        return {
            "drug": drug,
            "matched_drug": matched_drug,
            "reaction": reaction,
            "a": a,
            "b": b,
            "c": c,
            "d": d,
            "total_drug": total_drug,
            "total_reaction": total_reaction,
            "total_faers": total_faers,
            "source_urls": source_urls,
            "data_source": "openFDA FAERS event.json",
            "retrieved_at": timestamp,
            "status": "success" if total_drug > 0 else "drug_not_found",
            "disclaimer": DISCLAIMER
        }

    async def get_label_sections(self, drug: str) -> Dict[str, Any]:
        """
        Retrieve all core FDA package insert sections from openFDA drug labels:
        - Boxed Warning
        - Warnings and Precautions
        - Adverse Reactions
        - Contraindications
        - Drug Interactions
        - Indications and Usage
        - Overdosage

        Also extracts active ingredients and combination drug status.
        Supports sanitized inputs and international INN/USAN synonym resolution.
        """
        timestamp = current_iso_timestamp()
        candidates = extract_drug_candidates(drug)
        if not candidates:
            candidates = [drug.strip().upper()]

        trial_terms = list(candidates)
        for c in candidates:
            syns = get_synonyms_for_drug(c)
            for s in syns:
                if s not in trial_terms:
                    trial_terms.append(s)

        last_url = ""
        matched_drug = None

        empty_sections = {
            "boxed_warning": "",
            "warnings_and_precautions": "",
            "adverse_reactions": "",
            "contraindications": "",
            "drug_interactions": "",
            "indications_and_usage": "",
            "overdosage": ""
        }

        for term in trial_terms:
            clean_term = term.strip().upper()
            clean_stripped = strip_drug_dosage(clean_term).upper()
            variants = [clean_term]
            if clean_stripped and clean_stripped != clean_term:
                variants.append(clean_stripped)

            queries = []
            for v in variants:
                queries.extend([
                    f'openfda.generic_name:"{v}"',
                    f'openfda.brand_name:"{v}"',
                    f'openfda.substance_name:"{v}"'
                ])

            for query in queries:
                status, data, url = await self._fetch_with_backoff(OPENFDA_LABEL_URL, {"search": query, "limit": 1})
                last_url = url
                if status == 200 and "results" in data and len(data["results"]) > 0:
                    label = data["results"][0]
                    openfda_meta = label.get("openfda", {})

                    # Extract active moieties and combination status
                    substance_names = openfda_meta.get("substance_name", [])
                    generic_names = openfda_meta.get("generic_name", [])
                    brand_names = openfda_meta.get("brand_name", [])

                    active_ingredients = []
                    if substance_names:
                        active_ingredients = [s.title() for s in substance_names]
                    elif generic_names:
                        # Split by ' and ' or comma if combination
                        for g in generic_names:
                            parts = re.split(r'\s+and\s+|,\s*', g, flags=re.IGNORECASE)
                            active_ingredients.extend([p.strip().title() for p in parts if p.strip()])

                    is_combination = (
                        len(substance_names) > 1 or
                        any(" and " in g.lower() for g in generic_names) or
                        len(active_ingredients) > 1
                    )

                    boxed_warning = " ".join(label.get("boxed_warning", []))
                    warnings_and_precautions = " ".join(
                        label.get("warnings_and_precautions", []) or label.get("warnings", [])
                    )
                    adverse_reactions = " ".join(label.get("adverse_reactions", []))
                    contraindications = " ".join(label.get("contraindications", []))
                    drug_interactions = " ".join(label.get("drug_interactions", []))
                    indications_and_usage = " ".join(label.get("indications_and_usage", []))
                    overdosage = " ".join(label.get("overdosage", []))

                    matched_drug = term

                    return {
                        "drug": drug,
                        "matched_drug": matched_drug,
                        "has_label": True,
                        "is_combination": is_combination,
                        "active_ingredients": active_ingredients,
                        "brand_names": [b.title() for b in brand_names[:5]],
                        "sections": {
                            "boxed_warning": boxed_warning[:5000],
                            "warnings_and_precautions": warnings_and_precautions[:8000],
                            "adverse_reactions": adverse_reactions[:8000],
                            "contraindications": contraindications[:5000],
                            "drug_interactions": drug_interactions[:5000],
                            "indications_and_usage": indications_and_usage[:6000],
                            "overdosage": overdosage[:4000]
                        },
                        "source_url": url,
                        "data_source": "openFDA label.json",
                        "retrieved_at": timestamp,
                        "status": "success",
                        "disclaimer": DISCLAIMER
                    }

        return {
            "drug": drug,
            "matched_drug": None,
            "has_label": False,
            "is_combination": False,
            "active_ingredients": [],
            "brand_names": [],
            "sections": empty_sections,
            "source_url": last_url,
            "data_source": "openFDA label.json",
            "retrieved_at": timestamp,
            "status": "label_not_found",
            "disclaimer": DISCLAIMER
        }

    def evaluate_reaction_against_sections(
        self,
        drug: str,
        reaction: str,
        sections: Dict[str, str],
        matched_drug: Optional[str] = None,
        source_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Synchronously evaluate a reaction term against extracted FDA label sections
        with strict regulatory hierarchy and section attribution.
        """
        timestamp = current_iso_timestamp()
        rxn_lower = reaction.lower().strip()
        parts = rxn_lower.split()

        # Match in tiers of decreasing specificity. A more specific tier found in ANY
        # section wins over a looser tier, so e.g. "liver necrosis" (verbatim under
        # Overdosage) is not misattributed to a Boxed Warning merely mentioning "liver".
        tier_exact = [rxn_lower]
        tier_phrase = [" ".join(parts[-2:])] if len(parts) > 2 else []
        tier_loose = []
        if len(parts) > 1:
            tier_loose.extend([p for p in parts if len(p) > 3 and p not in {"acute", "chronic", "with", "from"}])
        if any(h in rxn_lower for h in ["hepatic", "hepatotoxicity", "liver"]):
            tier_loose.extend(["liver", "hepatic", "hepatotoxic", "liver failure", "liver injury"])
        elif any(k in rxn_lower for k in ["renal", "nephrotoxicity", "kidney"]):
            tier_loose.extend(["kidney", "renal", "nephro"])
        elif any(c in rxn_lower for c in ["cardiac", "cardiovascular", "heart"]):
            tier_loose.extend(["cardiac", "heart", "myocardial"])
        elif any(p in rxn_lower for p in ["pancreatitis", "pancreatic"]):
            tier_loose.extend(["pancreatitis", "pancreatic"])
        elif any(r in rxn_lower for r in ["rhabdomyolysis", "myopathy", "muscle"]):
            tier_loose.extend(["rhabdomyolysis", "myopathy", "muscle pain"])
        term_tiers = [t for t in (tier_exact, tier_phrase, tier_loose) if t]

        section_definitions = [
            ("adverse_reactions", "Adverse Reactions", "LABELED_ADVERSE_REACTION", True,
             "Explicitly listed in the official FDA Adverse Reactions section as an established drug-induced adverse event."),
            ("boxed_warning", "Boxed Warning", "LABELED_BOXED_WARNING", True,
             "Documented in an FDA Boxed Warning (Black Box Warning), indicating severe risk requiring clinician monitoring."),
            ("warnings_and_precautions", "Warnings and Precautions", "LABELED_WARNING_PRECAUTION", False,
             "Documented in Warnings and Precautions as a clinical risk factor or monitoring precaution; not formally classified as a primary adverse reaction listing."),
            ("contraindications", "Contraindications", "CONTRAINDICATED", False,
             "Listed in Contraindications as a pre-existing medical state in which the medication must not be administered."),
            ("indications_and_usage", "Indications and Usage", "INDICATION_USAGE", False,
             "Documented under Indications and Usage as the primary pathology being treated; represents potential confounding by indication rather than an adverse reaction."),
            ("drug_interactions", "Drug Interactions", "DRUG_INTERACTION", False,
             "Documented in Drug Interactions as a pharmacodynamic or pharmacokinetic interaction risk with concomitant agents."),
            ("overdosage", "Overdosage", "OVERDOSE_ONLY", False,
             "Documented strictly under Overdosage; reflects toxic manifestations observed upon supra-therapeutic exposure.")
        ]

        def find_matches(terms: List[str]) -> List[Dict[str, Any]]:
            matches = []
            for sec_key, sec_title, status_code, is_explicit_adr, evidence_class in section_definitions:
                sec_text = sections.get(sec_key, "")
                if not sec_text:
                    continue
                text_lower = sec_text.lower()
                for term in terms:
                    idx = text_lower.find(term)
                    if idx != -1:
                        start = max(0, idx - 150)
                        end = min(len(sec_text), idx + len(term) + 250)
                        snippet = sec_text[start:end].replace("\n", " ").strip()
                        if start > 0:
                            snippet = "..." + snippet
                        if end < len(sec_text):
                            snippet = snippet + "..."
                        snippet = snippet[:490]
                        matches.append({
                            "section_key": sec_key,
                            "exact_fda_document_section": sec_title,
                            "label_status": status_code,
                            "is_explicitly_adverse_reaction": is_explicit_adr,
                            "classification_of_evidence": evidence_class,
                            "supporting_text": snippet
                        })
                        break
            return matches

        # Primary attribution comes from the most specific tier with any hit;
        # all_matched_sections lists every section matched at any tier.
        primary = None
        all_sections: List[str] = []
        for terms in term_tiers:
            tier_matches = find_matches(terms)
            if tier_matches and primary is None:
                primary = tier_matches[0]
            for m in tier_matches:
                if m["exact_fda_document_section"] not in all_sections:
                    all_sections.append(m["exact_fda_document_section"])

        resolved_source_url = source_url or OPENFDA_LABEL_URL

        if primary:
            return {
                "drug": drug,
                "matched_drug": matched_drug or drug,
                "reaction": reaction,
                "is_in_label": True,
                "is_explicitly_adverse_reaction": primary["is_explicitly_adverse_reaction"],
                "label_status": primary["label_status"],
                "section": primary["section_key"],
                "exact_fda_document_section": primary["exact_fda_document_section"],
                "supporting_text": primary["supporting_text"],
                "classification_of_evidence": primary["classification_of_evidence"],
                "snippet": primary["supporting_text"],
                "all_matched_sections": all_sections,
                "source_url": resolved_source_url,
                "data_source": "openFDA label.json",
                "retrieved_at": timestamp,
                "disclaimer": DISCLAIMER
            }

        return {
            "drug": drug,
            "matched_drug": matched_drug or drug,
            "reaction": reaction,
            "is_in_label": False,
            "is_explicitly_adverse_reaction": False,
            "label_status": "UNLABELED",
            "section": "None",
            "exact_fda_document_section": "None",
            "supporting_text": f"The term '{reaction}' does not appear in Boxed Warning, Warnings & Precautions, Adverse Reactions, Contraindications, Indications, or Overdosage sections.",
            "classification_of_evidence": "Unlabeled in FDA approved prescribing information. Represents a prospective safety signal.",
            "snippet": f"The term '{reaction}' does not appear in any core FDA label sections.",
            "all_matched_sections": [],
            "source_url": resolved_source_url,
            "data_source": "openFDA label.json",
            "retrieved_at": timestamp,
            "disclaimer": DISCLAIMER
        }

    async def check_reaction_in_label(self, drug: str, reaction: str) -> Dict[str, Any]:
        """
        Check if a reaction term is present in any FDA label section with strict regulatory section attribution.
        """
        timestamp = current_iso_timestamp()
        label_res = await self.get_label_sections(drug)
        if not label_res.get("has_label"):
            return {
                "drug": drug,
                "reaction": reaction,
                "is_in_label": False,
                "is_explicitly_adverse_reaction": False,
                "label_status": "UNLABELED",
                "section": "None",
                "exact_fda_document_section": "None",
                "supporting_text": "No official FDA drug label found for this medication or its common synonyms in openFDA.",
                "classification_of_evidence": "Unverified / Label unavailable",
                "snippet": "No FDA drug label found for this drug or its common synonyms.",
                "source_url": label_res.get("source_url", OPENFDA_LABEL_URL),
                "data_source": "openFDA label.json",
                "retrieved_at": timestamp,
                "disclaimer": DISCLAIMER
            }

        return self.evaluate_reaction_against_sections(
            drug=drug,
            reaction=reaction,
            sections=label_res.get("sections", {}),
            matched_drug=label_res.get("matched_drug", drug),
            source_url=label_res.get("source_url")
        )

