"""Core configuration and settings."""

import os
import re
from pathlib import Path
from dataclasses import dataclass
from typing import Optional
from dotenv import load_dotenv

# Load .env explicitly from the project root directory
_env_file = Path(__file__).resolve().parent.parent / ".env"
if _env_file.exists():
    load_dotenv(dotenv_path=_env_file, override=True)
else:
    load_dotenv(override=True)


# Model ID alias mapping to automatically replace retired/legacy Claude model IDs
ANTHROPIC_MODEL_ALIASES: dict[str, str] = {
    "claude-3-5-sonnet-20240620": "claude-sonnet-5-5",
    "claude-3-7-sonnet-20250219": "claude-sonnet-5-5",
    "claude-3-5-sonnet-20241022": "claude-sonnet-5-5",
    "claude-3-5-sonnet-latest": "claude-sonnet-5-5",
    "claude-3-haiku-20240307": "claude-haiku-4-5-20251001",
    "claude-3-5-haiku-20241022": "claude-haiku-4-5-20251001",
    "claude-3-5-haiku-latest": "claude-haiku-4-5-20251001",
}

# QA-12 / QA-08: Fixture-to-oracle fallback alias map (used only when no exact fixture oracle file exists)
ORACLE_ALIAS_MAP: dict[str, str] = {
    "arc": "arc.json",
    "arc_genomics": "arc.json",
    "arc_run1": "arc.json",
    "arc_run2": "arc.json",
    "arc_run3": "arc.json",
    "arc_run4": "arc.json",
    "arc_overextracted": "arc.json",
}


def resolve_anthropic_model(model_name: Optional[str]) -> str:
    """Resolve legacy/retired model IDs or aliases to supported active model IDs."""
    if not model_name:
        return "claude-sonnet-5-5"
    cleaned = model_name.strip()
    return ANTHROPIC_MODEL_ALIASES.get(cleaned, cleaned)


def normalize_person_name(name: Optional[str], default: str = "[UNASSIGNED - TO BE CONFIRMED]") -> str:
    """Normalize user-entered person name, correcting inverted caps-lock (e.g., 'jAMES' -> 'James') while preserving valid casing and acronyms."""
    if not name:
        return default
    cleaned = name.strip()
    if not cleaned or cleaned.upper() == default.upper() or "UNASSIGNED" in cleaned.upper():
        return default
    words = cleaned.split()
    normalized_words = []
    for w in words:
        if len(w) > 1 and w[0].islower() and any(c.isupper() for c in w[1:]):
            # Inverted caps lock, e.g. jAMES -> James, tINA -> Tina, jUDY -> Judy
            normalized_words.append(w.title())
        elif w.islower():
            # All lower 'james' -> 'James'
            normalized_words.append(w.capitalize())
        elif w.isupper() and len(w) > 4:
            # Long all-upper name like 'CAROLINA' -> 'Carolina'
            normalized_words.append(w.capitalize())
        else:
            # Preserves title case ('James', 'McCullough', 'O'Connor') and short acronyms ('PMO', 'PM', 'QA')
            normalized_words.append(w)
    return " ".join(normalized_words)


def sanitize_report_text(text: Optional[str]) -> str:
    """Sanitize report text to remove references to SOW, Statement of Work, or external/source documents, making text self-contained, simplified, and concise."""
    if not text:
        return "" if text is None else str(text)

    cleaned = str(text)
    # Remove phrases like 'as stated in the SOW', 'per the SOW', 'in accordance with the SOW', 'detailed in SOW', etc.
    cleaned = re.sub(
        r'\b(?:as\s+(?:stated|defined|specified|referenced|stipulated|outlined|detailed)\s+in|per|in\s+accordance\s+with|according\s+to|based\s+on)\s+(?:the\s+)?(?:SOW|Statement\s+of\s+Work|source\s+documents?|input\s+documents?|contract\s+documents?)\b',
        '',
        cleaned,
        flags=re.IGNORECASE
    )
    # Replace standalone 'Statement of Work' or 'SOW' or 'source documents' with 'baseline' or 'project scope'
    cleaned = re.sub(r'\b(?:the\s+)?Statement\s+of\s+Work\b', 'project baseline', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b(?:the\s+)?SOW\b', 'project baseline', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b(?:the\s+)?(?:source|input)\s+documents?\b', 'project baseline', cleaned, flags=re.IGNORECASE)
    # Remove clause / section / slide / page references if they appear in text (e.g. 'in Section 3.2', 'Slide 4')
    cleaned = re.sub(r'\b(?:in\s+)?(?:Section|Clause|Slide|Page)\s+\d+(?:\.\d+)*\b', '', cleaned, flags=re.IGNORECASE)
    # Clean up double spaces, dangling punctuation
    cleaned = re.sub(r'\s{2,}', ' ', cleaned)
    cleaned = re.sub(r'\s+([,.:;])', r'\1', cleaned)
    cleaned = re.sub(r'^[,\s.:;-]+', '', cleaned)
    return cleaned.strip()


def strip_deliverable_boilerplate(text: Optional[str]) -> str:
    """HTL-120: Strip repetitive contractual governance disclaimers from deliverable descriptions and titles."""
    if not text:
        return "" if text is None else str(text)
    s = str(text)
    # Remove "...when committed in an agreed sprint; completion of the entire roadmap is not guaranteed."
    s = re.sub(
        r'\s*\(?\s*(?:(?:when|upon)\s+committed\s+in\s+an\s+agreed\s+sprint|subject\s+to\s+sprint\s+commitment)?\s*(?:;|,)?\s*completion\s+of\s+the\s+entire\s+roadmap\s+is\s+not\s+guaranteed\.?\)?',
        '',
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r'\s+when\s+committed\s+in\s+an\s+agreed\s+sprint\.?$',
        '',
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r'[,;:\s]+$', '', s)
    return s.strip()


def sanitize_financial_text(text: Optional[str]) -> str:
    """HTL-77: Systematically strip raw dollar figures, currency amounts, hourly rates, and milestone fees from text.
    
    Ensures zero financial figures appear in generated artifacts while preserving all legitimate numeric content
    (dates, percentages, durations, intervals, SLA windows, WBS codes, deliverable IDs, formulas).
    """
    if not text:
        return "" if text is None else str(text)

    s = str(text)

    # Formulas starting with '=' should remain intact
    if s.startswith("="):
        return s

    original = s

    # 1. Phrases with 'Fee of $12,345' -> 'Fee' (or 'Invoice of $12,345' -> 'Invoice')
    s = re.sub(
        r'\b(fee|invoice|payment|cost)\s+of\s+(?:\$|USD\s*|CAD\s*|EUR\s*|GBP\s*)[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion|thousand))?\b',
        r'\1',
        s,
        flags=re.IGNORECASE
    )

    # 2. '$19,650 fee' -> 'Fee'
    s = re.sub(
        r'(?:\$|USD\s*|CAD\s*|EUR\s*|GBP\s*)[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion|thousand))?\s+fee\b',
        'fee',
        s,
        flags=re.IGNORECASE
    )

    # 3. 'an amount of $12,345' / 'an amount of 100 USD' -> ''
    s = re.sub(
        r'\b(?:an?\s+)?(?:amount|cost|price|sum|total)\s+of\s+(?:(?:\$|USD\s*|CAD\s*|EUR\s*|GBP\s*)[\d,]+(?:\.\d+)?|[\d,]+(?:\.\d+)?\s*(?:USD|CAD|EUR|GBP|dollars?))(?:\s*(?:k|m|b|million|billion|thousand))?\b',
        '',
        s,
        flags=re.IGNORECASE
    )

    # 4. 'at / for / of $12,345' or 'at / for / of 120 USD' -> ''
    s = re.sub(
        r'\b(?:at|for|of)\s+(?:(?:\$|USD\s*|CAD\s*|EUR\s*|GBP\s*)[\d,]+(?:\.\d+)?|[\d,]+(?:,\d{3})*(?:\.\d+)?\s*(?:USD|CAD|EUR|GBP|dollars?))(?:\s*(?:k|m|b|million|billion|thousand))?(?:\s*(?:/|\bper\s+)\s*(?:hr|hour|day|wk|week|mo|month|yr|year))?\b',
        '',
        s,
        flags=re.IGNORECASE
    )

    # 5. Standalone currency figures: $19,650, $19,650.00, $50k, USD 50,000, 50,000 USD, 50 dollars
    s = re.sub(
        r'(?:\$|€|£|¥)\s*[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion|thousand))?(?:\s*(?:USD|CAD|EUR|GBP|dollars?))?(?:\s*(?:/|\bper\s+)\s*(?:hr|hour|day|wk|week|mo|month|yr|year))?',
        '',
        s,
        flags=re.IGNORECASE
    )

    # 6. ISO currency preceding numbers: USD 50,000 / CAD 1,000
    s = re.sub(
        r'\b(?:USD|CAD|EUR|GBP)\s+[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion|thousand))?(?:\s*(?:/|\bper\s+)\s*(?:hr|hour|day|wk|week|mo|month|yr|year))?\b',
        '',
        s,
        flags=re.IGNORECASE
    )

    # 7. Numbers followed by currency word/ISO: 50,000 USD, 50 dollars, 100 dollars / hr
    s = re.sub(
        r'\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:USD|CAD|EUR|GBP|dollars?)\b(?:\s*(?:/|\bper\s+)\s*(?:hr|hour|day|wk|week|mo|month|yr|year))?',
        '',
        s,
        flags=re.IGNORECASE
    )

    # 8. Standalone rates: 150/hr, 200 / hour, 50/day
    s = re.sub(
        r'\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:/|\bper\s+)\s*(?:hr|hour|day|wk|week|mo|month|yr|year)\b',
        '',
        s,
        flags=re.IGNORECASE
    )

    # If no financial substitutions were made, return original text untouched
    if s == original:
        return text

    # Clean up empty parens left over from removing figures, dangling punctuation, multiple spaces
    s = re.sub(r'(?<![A-Za-z0-9_])\(\s*\)', '', s)
    s = re.sub(r'\s{2,}', ' ', s)
    s = re.sub(r'\s+([,.:;])', r'\1', s)
    s = re.sub(r'([;:,])\s*([;:,])+', r'\1', s)
    s = re.sub(r'^[,\s.:;-]+', '', s)
    s = s.strip()

    # Capitalize cleanly if the first word became lower-case after stripping leading financial figure
    if s and s[0].islower():
        s = s[0].upper() + s[1:]

    return s


def _clean_env_str(val: Optional[str], default: str = "") -> str:
    """HTL-87: Strip leading/trailing whitespace and control characters (including \\r/\\n) from environment variables."""
    if val is None:
        return default
    return val.strip()


@dataclass
class AppConfig:
    inputs_dir: Path = Path(os.getenv("INPUTS_DIR", "inputs"))
    mock_inputs_dir: Path = Path(os.getenv("MOCK_INPUTS_DIR", "tests/fixtures/sow/mock_sow/inputs"))
    output_dir: Path = Path(os.getenv("OUTPUT_DIR", "output"))
    mock_output_dir: Path = Path(os.getenv("MOCK_OUTPUT_DIR", "output/Reports/Test"))
    default_provider: str = _clean_env_str(os.getenv("LLM_PROVIDER"), "anthropic").lower()
    anthropic_api_key: str = _clean_env_str(os.getenv("ANTHROPIC_API_KEY"), "")
    anthropic_model: str = resolve_anthropic_model(os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"))
    openai_api_key: str = _clean_env_str(os.getenv("OPENAI_API_KEY"), "")
    openai_model: str = _clean_env_str(os.getenv("OPENAI_MODEL"), "gpt-4o")
    temperature: float = float(os.getenv("TEMPERATURE", os.getenv("OPENAI_TEMPERATURE", "0.0")))
    default_governance_tier: str = _clean_env_str(os.getenv("DEFAULT_GOVERNANCE_TIER"), "Partnered")
    default_contract_type: str = _clean_env_str(os.getenv("DEFAULT_CONTRACT_TYPE"), "Time and Materials")
    max_tokens: int = int(os.getenv("MAX_TOKENS", "16384"))
    max_extraction_retries: int = int(os.getenv("MAX_EXTRACTION_RETRIES", "2"))
    max_scope_baseline_retries: int = int(os.getenv("MAX_SCOPE_BASELINE_RETRIES", "2"))
    max_task_planning_retries: int = int(os.getenv("MAX_TASK_PLANNING_RETRIES", "2"))
    max_task_plan_critique_retries: int = int(os.getenv("MAX_TASK_PLAN_CRITIQUE_RETRIES", "1"))
    max_deck_retries: int = int(os.getenv("MAX_DECK_RETRIES", "2"))
    llm_cache_mode: str = _clean_env_str(os.getenv("LLM_CACHE_MODE"), "off").lower()
    llm_cache_dir: Path = Path(os.getenv("LLM_CACHE_DIR", "tests/fixtures/llm_cache"))
    # HTL-13: which ReviewStorage backend a paused review run is persisted through, mirroring
    # LLM_PROVIDER and LLM_CACHE_MODE's existing pattern ("local" or "gcp"; "local" is the default
    # everywhere except a deployed Cloud Run instance, HTL-14).
    review_storage_backend: str = _clean_env_str(os.getenv("REVIEW_STORAGE_BACKEND"), "local").lower()
    deck_template_path: Path = Path(os.getenv("DECK_TEMPLATE_PATH", "templates/Toptal_Presentation_Template.pptx"))
    client_deck_template_path: Path = Path(os.getenv("CLIENT_DECK_TEMPLATE_PATH", "templates/Project_Kickoff_Deck_TEMPLATE.pptx"))
    governance_deck_template_path: Path = Path(os.getenv("GOVERNANCE_DECK_TEMPLATE_PATH", "templates/PS_Governance Kickoff_TEMPLATE.pptx"))
    # HTL-27 / HTL-87: the app's "Advanced (admin)" section passphrase. In production this is read from a
    # Secret Manager value exposed as this same environment variable; surrounding whitespace/control chars
    # are stripped at load time.
    admin_passphrase: str = _clean_env_str(os.getenv("ADMIN_PASSPHRASE"), "dev-only-change-me")
    # HTL-46 / HTL-87: the app's shared generation passphrase gate protecting billed LLM generation actions.
    # In production this is read from Secret Manager (generation-passphrase); surrounding whitespace/control chars
    # are stripped at load time.
    generation_passphrase: str = _clean_env_str(os.getenv("GENERATION_PASSPHRASE"), "dev-generation-only-change-me")
    # DEL-01: shared OAuth credentials for internal Toptal Workspace Google Drive native export.
    # In production these are read from Secret Manager (drive-export-refresh-token, drive-export-client-id,
    # drive-export-client-secret) and exposed via --set-secrets.
    drive_export_refresh_token: str = _clean_env_str(os.getenv("DRIVE_EXPORT_REFRESH_TOKEN"), "")
    drive_export_client_id: str = _clean_env_str(os.getenv("DRIVE_EXPORT_CLIENT_ID"), "")
    drive_export_client_secret: str = _clean_env_str(os.getenv("DRIVE_EXPORT_CLIENT_SECRET"), "")
    # BRG-01: Cloud SQL PostgreSQL connection settings (IAM database authentication).
    gcp_project: str = _clean_env_str(
        os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCP_PROJECT"),
        "toptal-delivery-apps",
    )
    cloud_sql_instance_connection_name: str = _clean_env_str(os.getenv("CLOUD_SQL_INSTANCE_CONNECTION_NAME"), "")
    cloud_sql_region: str = _clean_env_str(os.getenv("CLOUD_SQL_REGION"), "us-east1")
    cloud_sql_instance_name: str = _clean_env_str(os.getenv("CLOUD_SQL_INSTANCE_NAME"), "pg16-private")
    cloud_sql_db: str = _clean_env_str(os.getenv("CLOUD_SQL_DB"), "startup_kit")
    cloud_sql_iam_user: str = _clean_env_str(os.getenv("CLOUD_SQL_IAM_USER"), "")

    def __post_init__(self) -> None:
        """HTL-87: Strip whitespace and control characters from all secret and string fields upon instantiation."""
        if isinstance(self.anthropic_api_key, str):
            self.anthropic_api_key = self.anthropic_api_key.strip()
        if isinstance(self.openai_api_key, str):
            self.openai_api_key = self.openai_api_key.strip()
        if isinstance(self.admin_passphrase, str):
            self.admin_passphrase = self.admin_passphrase.strip()
        if isinstance(self.generation_passphrase, str):
            self.generation_passphrase = self.generation_passphrase.strip()
        if isinstance(self.drive_export_refresh_token, str):
            self.drive_export_refresh_token = self.drive_export_refresh_token.strip()
        if isinstance(self.drive_export_client_id, str):
            self.drive_export_client_id = self.drive_export_client_id.strip()
        if isinstance(self.drive_export_client_secret, str):
            self.drive_export_client_secret = self.drive_export_client_secret.strip()
        if isinstance(self.gcp_project, str):
            self.gcp_project = self.gcp_project.strip()
        if isinstance(self.cloud_sql_instance_connection_name, str):
            self.cloud_sql_instance_connection_name = self.cloud_sql_instance_connection_name.strip()
        if isinstance(self.cloud_sql_region, str):
            self.cloud_sql_region = self.cloud_sql_region.strip()
        if isinstance(self.cloud_sql_instance_name, str):
            self.cloud_sql_instance_name = self.cloud_sql_instance_name.strip()
        if isinstance(self.cloud_sql_db, str):
            self.cloud_sql_db = self.cloud_sql_db.strip()
        if isinstance(self.cloud_sql_iam_user, str):
            self.cloud_sql_iam_user = self.cloud_sql_iam_user.strip()
        if isinstance(self.default_provider, str):
            self.default_provider = self.default_provider.strip().lower()
        if isinstance(self.anthropic_model, str):
            self.anthropic_model = self.anthropic_model.strip()
        if isinstance(self.openai_model, str):
            self.openai_model = self.openai_model.strip()
        if isinstance(self.default_governance_tier, str):
            self.default_governance_tier = self.default_governance_tier.strip()
        if isinstance(self.default_contract_type, str):
            self.default_contract_type = self.default_contract_type.strip()
        if isinstance(self.llm_cache_mode, str):
            self.llm_cache_mode = self.llm_cache_mode.strip().lower()
        if isinstance(self.review_storage_backend, str):
            self.review_storage_backend = self.review_storage_backend.strip().lower()


DECK_TEMPLATE_PATH: Path = Path(os.getenv("DECK_TEMPLATE_PATH", "templates/Toptal_Presentation_Template.pptx"))
CLIENT_DECK_TEMPLATE_PATH: Path = Path(os.getenv("CLIENT_DECK_TEMPLATE_PATH", "templates/Project_Kickoff_Deck_TEMPLATE.pptx"))
GOVERNANCE_DECK_TEMPLATE_PATH: Path = Path(os.getenv("GOVERNANCE_DECK_TEMPLATE_PATH", "templates/PS_Governance Kickoff_TEMPLATE.pptx"))


# Tool reserved prefixes that must never be classified as SOW identifiers (v6 Section 1.1)
TOOL_RESERVED_PREFIXES: set[str] = {
    "DEL", "WP", "RSK", "ISS", "DEP", "ASM", "AMB", "Q", "M", "MS", "CP", "COM", "DEC", "ACT", "ACT-REQ", "RAID", "G01", "G"
}

# Configurable, ordered list of (Kind, Pattern) tuples for SOW reference detection (v6 Section 1.1)
SOW_REFERENCE_PATTERNS: list[tuple[str, str]] = [
    ("Story ID", r"\b[A-Z][A-Z0-9]{1,9}-\d{2,6}\b"),
    ("Deliverable number", r"\b(?:Deliverable\s+\d+(?:\.\d+)*|D\d+(?:\.\d+)*|Work\s+Output\s+\d+(?:\.\d+)*|WO-\d+(?:\.\d+)*)\b"),
    ("Task or WBS code", r"\b(?:Task|WBS)\s+\d+(?:\.\d+)*\b"),
    ("Section", r"\b(?:Section|Clause|§)\s*\d+(?:\.\d+)*\b"),
]


def is_tool_reserved_id(identifier: str) -> bool:
    """Check if identifier uses one of the internal tool-reserved prefixes (v6 Section 1.1)."""
    if not identifier:
        return False
    ident_upper = identifier.strip().upper()
    parts = ident_upper.split("-")
    if len(parts) >= 2:
        prefix1 = parts[0]
        prefix_full = "-".join(parts[:-1])
        if prefix1 in TOOL_RESERVED_PREFIXES or prefix_full in TOOL_RESERVED_PREFIXES:
            return True
    return False


def detect_sow_reference_kind(ref: str) -> Optional[str]:
    """Detect reference kind for an identifier string using SOW_REFERENCE_PATTERNS (v6 Section 1.1)."""
    if not ref:
        return None
    ref_clean = ref.strip()
    norm = normalize_sow_reference(ref_clean)
    if norm.startswith("SYNTH:"):
        return "Synthetic"
    for kind, pattern in SOW_REFERENCE_PATTERNS:
        m = re.search(pattern, ref_clean, re.IGNORECASE)
        if m:
            if kind == "Story ID" and is_tool_reserved_id(ref_clean):
                continue
            return kind
    return None


def extract_sow_references_with_kind(text: str) -> list[tuple[str, str]]:
    """Extract all SOW references and their kinds from text in appearance order (v6 Section 1.1)."""
    if not text:
        return []
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    matched_spans: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        for s_start, s_end in matched_spans:
            if not (end <= s_start or start >= s_end):
                return True
        return False

    # Synthetic references pattern: SOW-{phase code or milestone ID}-{nn}, SOW-{nn}, or milestone/phase synthetic references in any token order (e.g. M1-WO-01, WO-M1-01, P1-WO-01, 01-M1-WO)
    synthetic_pattern = (
        r"\b(?:"
        r"SOW-(?:[A-Za-z0-9]+-)?\d{1,6}"
        r"|(?:M\d+|P\d+[a-z]?)-[A-Za-z0-9]+-\d{1,6}"
        r"|[A-Za-z0-9]+-(?:M\d+|P\d+[a-z]?)-\d{1,6}"
        r"|\d{1,6}-(?:M\d+|P\d+[a-z]?)-[A-Za-z0-9]+"
        r"|(?:M\d+|P\d+[a-z]?)-\d{1,6}-[A-Za-z0-9]+"
        r"|[A-Za-z0-9]+-\d{1,6}-(?:M\d+|P\d+[a-z]?)"
        r")\b"
    )
    for m in re.finditer(synthetic_pattern, text, re.IGNORECASE):
        start, end = m.span()
        if not _overlaps(start, end):
            matched_spans.append((start, end))
            val = m.group(0).strip()
            if val.upper() not in seen:
                seen.add(val.upper())
                results.append((val, "Synthetic"))

    # Plural deliverable patterns: e.g. "Deliverables 2.2 and 3.1", "Deliverables 1.1, 2.2 and 3.3"
    plural_deliv_pattern = r"\bDeliverables\s+((?:\d+(?:\.\d+)*\s*(?:,|and|&)\s*)+\d+(?:\.\d+)*)\b"
    for m in re.finditer(plural_deliv_pattern, text, re.IGNORECASE):
        start, end = m.span()
        if not _overlaps(start, end):
            matched_spans.append((start, end))
            num_str = m.group(1)
            nums = re.findall(r"\b\d+(?:\.\d+)*\b", num_str)
            for num in nums:
                deliv_id = f"Deliverable {num}"
                if deliv_id.upper() not in seen:
                    seen.add(deliv_id.upper())
                    results.append((deliv_id, "Deliverable number"))

    # Plural work output patterns: e.g. "Work Outputs 1 and 2", "Work Outputs 1.1, 2.2 and 3.3"
    plural_wo_pattern = r"\bWork\s+Outputs\s+((?:\d+(?:\.\d+)*\s*(?:,|and|&)\s*)+\d+(?:\.\d+)*)\b"
    for m in re.finditer(plural_wo_pattern, text, re.IGNORECASE):
        start, end = m.span()
        if not _overlaps(start, end):
            matched_spans.append((start, end))
            num_str = m.group(1)
            nums = re.findall(r"\b\d+(?:\.\d+)*\b", num_str)
            for num in nums:
                wo_id = f"Work Output {num}"
                if wo_id.upper() not in seen:
                    seen.add(wo_id.upper())
                    results.append((wo_id, "Deliverable number"))

    # Plural task patterns: e.g. "Tasks 1.1 and 1.2"
    plural_task_pattern = r"\b(?:Tasks|WBS)\s+((?:\d+(?:\.\d+)*\s*(?:,|and|&)\s*)+\d+(?:\.\d+)*)\b"
    for m in re.finditer(plural_task_pattern, text, re.IGNORECASE):
        start, end = m.span()
        if not _overlaps(start, end):
            matched_spans.append((start, end))
            num_str = m.group(1)
            nums = re.findall(r"\b\d+(?:\.\d+)*\b", num_str)
            for num in nums:
                task_id = f"Task {num}"
                if task_id.upper() not in seen:
                    seen.add(task_id.upper())
                    results.append((task_id, "Task or WBS code"))

    for kind, pattern in SOW_REFERENCE_PATTERNS:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            start, end = m.span()
            if _overlaps(start, end):
                continue
            matched_spans.append((start, end))
            val = m.group(0).strip()
            if kind == "Story ID" and is_tool_reserved_id(val):
                continue
            if val.upper() not in seen:
                seen.add(val.upper())
                results.append((val, kind))

    # Sort by appearance position in text
    def _pos(item: tuple[str, str]) -> int:
        idx = text.find(item[0])
        if idx < 0:
            # Check if number part appears
            num_match = re.search(r"\d+(?:\.\d+)*", item[0])
            if num_match:
                idx = text.find(num_match.group(0))
        return idx if idx >= 0 else 999999

    results.sort(key=_pos)
    return results


def extract_sow_references(text: str) -> list[str]:
    """Extract unique SOW references from text in appearance order (v6 Section 1.1)."""
    return [ref for ref, _ in extract_sow_references_with_kind(text)]


def _normalize_num(num_str: str) -> str:
    """Normalize numeric reference component by stripping leading zeros from integers and dotted numbers."""
    parts = num_str.split(".")
    try:
        norm_parts = [str(int(p)) for p in parts]
        return ".".join(norm_parts)
    except ValueError:
        return num_str.lstrip("0") or "0"


def normalize_sow_reference(ref: str) -> str:
    """Normalize SOW reference identifier into a canonical form for comparison (MAP-08, MAP-14).

    Order-independent for compound synthetic references:
    - M1-WO-01, WO-M1-01, 01-M1-WO, WO-01-M1 -> SYNTH:M1:WO:1
    - P1-WO-02, WO-P1-02 -> SYNTH:P1:WO:2
    - M1-DEL-01, DEL-M1-01 -> SYNTH:M1:DEL:1
    - SOW-P1-01, P1-SOW-01, SOW-M1-01, M1-SOW-01 -> SYNTH:P1:1 / SYNTH:M1:1
    - SOW-01, SOW-1 -> SYNTH:1
    - WO-01, Work Output 1 -> WO:1
    - Deliverable 1, D01, DEL-01 -> DEL:1
    - Story 1, Story 01, STORY-12 -> STORY:1, STORY:12
    - Task 1, TASK-01, T-01 -> TASK:1
    - WBS 1.1 -> WBS:1.1
    - Section 3.1, Clause 4, § 2.1 -> SECTION:3.1, SECTION:4, SECTION:2.1
    - PROJ-101 -> PROJ:101
    """
    if not ref:
        return ""
    s = ref.strip()

    # 1. Check for compound milestone/phase synthetic reference in any token ordering.
    tokens = [t.strip() for t in re.split(r"[\s\-_#/]+", s) if t.strip()]
    if len(tokens) >= 2:
        phase_token = None
        num_token = None
        kind_token = None
        other_tokens = []

        for tok in tokens:
            if re.fullmatch(r"(?:Milestone\s*)?M\d+(?:\.\d+)*|(?:Phase\s*)?P\d+[a-z]?", tok, re.IGNORECASE):
                if phase_token is None:
                    phase_token = re.sub(r"^(?:Milestone|Phase)\s*", "", tok, flags=re.IGNORECASE).upper()
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"\d+(?:\.\d+)*", tok):
                if num_token is None:
                    num_token = _normalize_num(tok)
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"Work\s*Outputs?|WO", tok, re.IGNORECASE):
                if kind_token is None:
                    kind_token = "WO"
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"Deliverables?|DEL|D", tok, re.IGNORECASE):
                if kind_token is None:
                    kind_token = "DEL"
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"SOW", tok, re.IGNORECASE):
                if kind_token is None:
                    kind_token = "SOW"
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"Story|Stories", tok, re.IGNORECASE):
                if kind_token is None:
                    kind_token = "STORY"
                else:
                    other_tokens.append(tok)
            elif re.fullmatch(r"Tasks?|TASK|T", tok, re.IGNORECASE):
                if kind_token is None:
                    kind_token = "TASK"
                else:
                    other_tokens.append(tok)
            else:
                other_tokens.append(tok)

        if phase_token and num_token:
            if not other_tokens:
                if kind_token and kind_token != "SOW":
                    return f"SYNTH:{phase_token}:{kind_token}:{num_token}"
                return f"SYNTH:{phase_token}:{num_token}"
            elif len(other_tokens) == 1 and not kind_token:
                custom_kind = other_tokens[0].upper()
                return f"SYNTH:{phase_token}:{custom_kind}:{num_token}"

    # 2. Work Output: WO-01, WO 1, Work Output 1, Work Output-01, Work Output #1, WO1
    m = re.fullmatch(r"(?:Work\s+Output[s]?|WO)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"WO:{_normalize_num(m.group(1))}"

    # 3. Deliverable: Deliverable 1, Deliverable 1.1, D1, D01, D-01, DEL-01, DEL-1
    m = re.fullmatch(r"(?:Deliverable[s]?|DEL|D)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"DEL:{_normalize_num(m.group(1))}"

    # 4. Phased Synthetic: SOW-P1-01, SOW-P2a-02, SOW-M1-01
    m = re.fullmatch(r"SOW[\s\-_#]*([A-Za-z0-9]+)[\s\-_#]+(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"SYNTH:{m.group(1).upper()}:{_normalize_num(m.group(2))}"

    # 5. Unphased Synthetic: SOW-01, SOW-1
    m = re.fullmatch(r"SOW[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"SYNTH:{_normalize_num(m.group(1))}"

    # 6. Real Story: Story 1, Story 01, Story-01, STORY-12, STORY-01
    m = re.fullmatch(r"(?:Story|Stories|STORY)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"STORY:{_normalize_num(m.group(1))}"

    # 7. Task / WBS: Task 1, Task 01, Task 1.1, TASK-01, T-01
    m = re.fullmatch(r"(?:Task[s]?|TASK|T)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"TASK:{_normalize_num(m.group(1))}"

    m = re.fullmatch(r"(?:WBS)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"WBS:{_normalize_num(m.group(1))}"

    # 8. Section / Clause: Section 3.1, Clause 4, § 2.1
    m = re.fullmatch(r"(?:Section[s]?|Sec\.?|Clause|§)[\s\-_#]*(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"SECTION:{_normalize_num(m.group(1))}"

    # 9. Generic Prefix-Number: PROJ-101, JIRA-101, FEAT-01
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]{1,9})[\s\-_#]+(\d+(?:\.\d+)*)", s, re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}:{_normalize_num(m.group(2))}"

    return " ".join(s.upper().split())


config = AppConfig()
