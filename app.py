# app.py
#
# FAOA Tool 2 — Annual Form 990-EZ Report Generator
#
# What this app does
# - Ingests up to 12 monthly CSVs produced by FAOA Tool 1 (the monthly classifier),
#   including legacy months produced by the old (Form 1023-era) Tool 1.
# - Produces the numbers to type into Form 990-EZ (Part I lines 1-21, Item L,
#   Part II, Part III lines 28-32), in whole dollars, computed the way the form
#   computes them, plus supporting schedules (O, B, G, A support), a 1099-NEC
#   summary, and one consolidated list of filing checks.
# - Exports an Excel workbook, a plain-text report, and a combined transactions CSV.
#
# Notes
# - Nothing is stored. All processing is in memory.
# - Calculation logic lives in pure functions (no Streamlit calls) so it can be tested.
# - Line labels follow the 2025 Form 990-EZ; update the constants below when the
#   2026 revision is released.

from __future__ import annotations

import datetime as dt
import hmac
import io
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
try:  # openpyxl is only needed for the Excel download; the app still runs without it.
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    OPENPYXL_ERROR = ""
except ImportError as _e:  # pragma: no cover
    Workbook = Alignment = Font = PatternFill = get_column_letter = None
    OPENPYXL_ERROR = (f"The Excel library (openpyxl) is not installed ({_e}). Add 'openpyxl' to requirements.txt "
                      "next to app.py, then reboot the app from 'Manage app'.")

try:  # Streamlit is only needed for the UI; the pure functions run without it.
    import streamlit as st
except ImportError:  # pragma: no cover
    st = None


# =============================================================================
# CONSTANTS — form layout, mappings, thresholds, labels
# =============================================================================

APP_NAME = "FAOA Form 990-EZ Annual Report"
REPORT_TITLE_TEMPLATE = "FAOA Form 990-EZ Annual Report — Tax Year {year}"
ORG_NAME = "Foreign Area Officer Association (FAOA)"
DEFAULT_TAX_YEAR = 2026
FORM_REVISION_USED = "2025 Form 990-EZ"  # line wording below is from this revision

MONTH_ABBR = {1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
              7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec"}

# --- Tool 1 monthly CSV format (current) -------------------------------------
CURRENT_COLUMNS = [
    "Year", "Month", "Date", "Description", "Amount",
    "Itemization Preset", "Itemization Label (Common)", "Sponsor Name",
    "Grant Recipient", "1099-NEC Payee", "Member/Event Label", "Event Location",
    "Event Purpose", "Potential Sponsorship", "Needs Further Investigation",
    "Form 990 Revenue Line", "Form 990 Expense Line", "Form 990 Functional Category",
    "Program Service (Part III)", "Itemization Label (990)", "Form 990-EZ Line",
]
CORE_REQUIRED_COLUMNS = ["Year", "Month", "Date", "Description", "Amount"]
LEGACY_1023_COLUMNS = [
    "IRS Category (1023)", "IRS Category Code (1023)",
    "IRS Category Label (1023)", "Itemization Label (1023)",
]
# Columns the old Tool 1 never produced (what legacy months cannot support)
LEGACY_MISSING_COLUMNS = ["Grant Recipient", "1099-NEC Payee",
                          "Program Service (Part III)", "Form 990-EZ Line"]
TOOL2_COLUMNS = ["Source File", "Legacy Month", "Tool 2 Notes"]
EXPORT_COLUMNS = CURRENT_COLUMNS + TOOL2_COLUMNS
LABEL_COLUMNS = ["Itemization Label (990)", "Itemization Label (Common)", "Itemization Preset"]

# --- Form 990-EZ Part I -------------------------------------------------------
EZ_REVENUE_LINES = ["1", "2", "3", "4", "5a", "6a", "6b", "7a", "8"]
EZ_EXPENSE_LINES = ["6c", "10", "11", "12", "13", "14", "15", "16"]
EZ_LINE17_LINES = ["10", "11", "12", "13", "14", "15", "16"]  # 6c is NOT in line 17
EZ_MANUAL_LINES = ["5b", "7b", "19", "20"]
EZ_ENTRY_LINES = EZ_REVENUE_LINES + ["5b", "6c", "7b"] + EZ_LINE17_LINES + ["19", "20"]
EZ_COMPUTED_LINES = ["5c", "6d", "7c", "9", "17", "18", "21", "L"]

PART_I_ORDER = ["1", "2", "3", "4", "5a", "5b", "5c", "6a", "6b", "6c", "6d",
                "7a", "7b", "7c", "8", "9", "10", "11", "12", "13", "14", "15",
                "16", "17", "18", "19", "20", "21", "L"]

EZ_LINE_LABELS = {
    "1": "Contributions, gifts, grants, and similar amounts received",
    "2": "Program service revenue including government fees and contracts",
    "3": "Membership dues and assessments",
    "4": "Investment income",
    "5a": "Gross amount from sale of assets other than inventory",
    "5b": "Less: cost or other basis and sales expenses",
    "5c": "Gain or (loss) from sale of assets other than inventory (subtract line 5b from line 5a)",
    "6": "Gaming and fundraising events:",
    "6a": "Gross income from gaming (attach Schedule G if greater than $15,000)",
    "6b": ("Gross income from fundraising events (not including $ {paren} of contributions from "
           "fundraising events reported on line 1) (attach Schedule G if the sum of such gross income "
           "and contributions exceeds $15,000)"),
    "6c": "Less: direct expenses from gaming and fundraising events",
    "6d": "Net income or (loss) from gaming and fundraising events (add lines 6a and 6b and subtract line 6c)",
    "7a": "Gross sales of inventory, less returns and allowances",
    "7b": "Less: cost of goods sold",
    "7c": "Gross profit or (loss) from sales of inventory (subtract line 7b from line 7a)",
    "8": "Other revenue (describe in Schedule O)",
    "9": "Total revenue. Add lines 1, 2, 3, 4, 5c, 6d, 7c, and 8",
    "10": "Grants and similar amounts paid (list in Schedule O)",
    "11": "Benefits paid to or for members",
    "12": "Salaries, other compensation, and employee benefits",
    "13": "Professional fees and other payments to independent contractors",
    "14": "Occupancy, rent, utilities, and maintenance",
    "15": "Printing, publications, postage, and shipping",
    "16": "Other expenses (describe in Schedule O)",
    "17": "Total expenses. Add lines 10 through 16",
    "18": "Excess or (deficit) for the year (subtract line 17 from line 9)",
    "19": ("Net assets or fund balances at beginning of year (from line 27, column (A)) "
           "(must agree with end-of-year figure reported on prior year's return)"),
    "20": "Other changes in net assets or fund balances (explain in Schedule O)",
    "21": "Net assets or fund balances at end of year. Combine lines 18 through 20",
    "L": ("Add lines 5b, 6c, and 7b to line 9 to determine gross receipts. If gross receipts are $200,000 "
          "or more, or if total assets (Part II, column (B)) are $500,000 or more, file Form 990 instead of "
          "Form 990-EZ"),
}
EZ_SHORT_LABELS = {
    "1": "Contributions", "2": "Program service revenue", "3": "Membership dues",
    "4": "Investment income", "5a": "Gross sale of assets", "6a": "Gaming gross income",
    "6b": "Fundraising events gross income", "6c": "Direct expenses of gaming/fundraising events",
    "7a": "Gross sales of inventory", "8": "Other revenue", "10": "Grants paid",
    "11": "Benefits paid to/for members", "12": "Salaries/compensation",
    "13": "Professional fees & independent contractors", "14": "Occupancy",
    "15": "Printing/publications/postage/shipping", "16": "Other expenses",
}
# Heading items (above Part I on the form) and Parts IV-VI items the data can answer
PART_I_TITLE = "Part I — Revenue, Expenses, and Changes in Net Assets or Fund Balances"
HEADING_LABELS = {
    "G": "Accounting Method",
    "H": "Check if the organization is not required to attach Schedule B (Form 990)",
    "J": "Tax-exempt status (check only one)",
    "L": EZ_LINE_LABELS["L"],
}
ORG_ACCOUNTING_METHOD = "Cash"
ORG_EXEMPT_STATUS = "501(c)(3)"
OTHER_ITEM_LABELS = {
    "IV": "Part IV — List of officers, directors, trustees, and key employees",
    "35a": ("Did the organization have unrelated business gross income of $1,000 or more during the year from "
            "business activities (such as those reported on lines 2, 6a, and 7a, among others)?"),
    "50": ("Five highest compensated employees (other than officers, directors, trustees, and key employees) "
           "who each received more than $100,000 — if there is none, enter \"None\""),
    "51": ("Five highest compensated independent contractors who each received more than $100,000 — "
           "if there is none, enter \"None\""),
    "52": "Did the organization complete Schedule A? (All section 501(c)(3) organizations must attach it)",
}

LINE_6B_PAREN_LABEL = ("6b parenthetical — contributions from fundraising events reported on line 1 "
                       "(the \"not including $___\" amount)")

# --- Part II ------------------------------------------------------------------
PART_II_ORDER = ["22", "23", "24", "25", "26", "27"]
PART_II_LABELS = {
    "22": "Cash, savings, and investments",
    "23": "Land and buildings",
    "24": "Other assets (describe in Schedule O)",
    "25": "Total assets",
    "26": "Total liabilities (describe in Schedule O)",
    "27": "Net assets or fund balances (line 27 of column (B) must agree with line 21)",
}

# --- Part III -----------------------------------------------------------------
PART_III_PURPOSE_LABEL = "What is the organization's primary exempt purpose?"
PART_III_LINE_LABELS = {
    "28": "Program service accomplishment 1 (expenses on line 28a)",
    "29": "Program service accomplishment 2 (expenses on line 29a)",
    "30": "Program service accomplishment 3 (expenses on line 30a)",
    "31": "Other program services (describe in Schedule O) (expenses on line 31a)",
    "32": "Total program service expenses (add lines 28a through 31a)",
}
PART_III_TOP_LINES = ["28", "29", "30"]
BLANK_PROGRAM_SERVICE = "(no program service)"

# Program services — used ONLY to infer legacy rows; grouping uses whatever values appear.
PROGRAM_SERVICE_NAMES = [
    "FAOA Journal", "Scholarships & PME Awards", "FAO Shine Spouse Grants",
    "Chapter & Member Events", "FAO Bridge Program", "Member Outreach", "Other program services",
]
DEFAULT_PROGRAM_SERVICE = "Other program services"
# Keyword rules (first match wins). Approximates Tool 1's infer_program_service —
# replace with Tool 1's exact rules if they differ.
PROGRAM_SERVICE_INFERENCE_RULES: List[Tuple[Tuple[str, ...], str]] = [
    (("journal",), "FAOA Journal"),
    (("shine",), "FAO Shine Spouse Grants"),
    (("scholarship", "pme", "award"), "Scholarships & PME Awards"),
    (("bridge",), "FAO Bridge Program"),
    (("outreach", "recruit", "website", "newsletter", "membership drive"), "Member Outreach"),
    (("chapter", "member event", "luncheon", "reception", "social", "event"), "Chapter & Member Events"),
]

# --- Form 990 -> 990-EZ mapping (must match Tool 1: REVENUE_990_TO_EZ, EXPENSE_990_TO_EZ) ---
REVENUE_990_TO_EZ = {
    "1a": "1", "1c": "1", "1d": "1", "1e": "1", "1f": "1",
    "1b": "3",
    "2": "2",
    "3": "4", "4": "4", "5": "4", "6": "4",
    "7": "5a",
    "8": "6b",
    "9": "6a",
    "10": "7a",
    "11": "8",
}
EXPENSE_990_TO_EZ = {
    "1": "10", "2": "10", "3": "10",
    "4": "11",
    "5": "12", "6": "12", "7": "12", "8": "12", "9": "12", "10": "12",
    "11": "13", "11a": "13", "11b": "13", "11c": "13", "11d": "13", "11e": "13", "11f": "13", "11g": "13",
    "16": "14",
    "12": "16", "13": "16", "14": "16", "15": "16",
    "17": "16", "18": "16", "19": "16", "20": "16", "21": "16", "22": "16", "23": "16", "24": "16",
}
FUNDRAISING_EVENT_PREFIX = "fundraising event"   # label starts with -> 6c (expenses)
FUNDRAISING_MARKETING_MARKER = "(marketing)"      # ...unless it contains this
POSTAGE_KEYWORDS = ("postage", "printing", "shipping", "mailing")  # -> 15 (expenses)
CONTRIBUTION_EVENT_990_CODE = "1c"                # Form 990 Part VIII line 1c (fundraising-event contributions)

# Legacy fix: old Tool 1 left the expense line blank for 1023 category 15 (grants paid)
LEGACY_GRANT_1023_CATEGORY = "15"
LEGACY_GRANT_990_EXPENSE_LINE = "2 - Grants and other assistance to domestic individuals"

# --- Itemization labels Tool 2 relies on (exact Tool 1 text) ------------------
LABEL_JOURNAL_ADS = "Journal ads"
LABEL_GALA_TICKETS = "Fundraising Event – Gala (tickets)"
LABEL_5K_REGISTRATIONS = "Fundraising Event – 5/10K (registrations)"
LABEL_GALA_SPONSORSHIP = "Fundraising Event – Gala (sponsorship)"
LABEL_CHIEF_OF_STAFF = "Contractor – Chief of Staff (1099-NEC)"
LABEL_SHINE_GRANT = "Grant – FAO Shine Spouse"

VALID_FUNCTIONAL_CATEGORIES = ["Program", "M&G", "Fundraising"]

# --- Thresholds (dollars) -----------------------------------------------------
SCHEDULE_B_GENERAL_THRESHOLD = 5_000
SCHEDULE_B_SPECIAL_RULE_PCT = Decimal("0.02")  # greater of $5,000 or 2% of line 1
GRANT_LISTING_THRESHOLD = 5_000                # list grantees with MORE than this
SCHEDULE_G_THRESHOLD = 15_000                  # more than this
UBI_GROSS_THRESHOLD = 1_000                    # Part V line 35a: $1,000 or more
PART_VI_LINE51_THRESHOLD = 100_000             # contractors paid more than this
GROSS_RECEIPTS_FORM990_LIMIT = 200_000         # gross receipts >= this -> Form 990
TOTAL_ASSETS_FORM990_LIMIT = 500_000           # total assets >= this -> Form 990
GROSS_RECEIPTS_990N_LIMIT = 50_000             # info only

# 1099-NEC threshold by payment year (dollars). <=2025: $600; 2026: $2,000; indexed from 2027.
NEC_THRESHOLD_THROUGH_2025 = 600
NEC_THRESHOLDS_BY_YEAR = {2026: 2_000}  # add 2027+ inflation-adjusted amounts here when published

SEV_BLOCKER, SEV_REVIEW, SEV_INFO = "Blocker", "Review", "Info"
SEVERITY_ORDER = {SEV_BLOCKER: 0, SEV_REVIEW: 1, SEV_INFO: 2}

INVALID_CODE = "?"


# =============================================================================
# PURE HELPERS — money, codes, labels, dates
# =============================================================================

def to_cents(value) -> Optional[int]:
    """Parse an amount string ('1,234.56', '$-12', '(45.00)') into integer cents. None if unparseable."""
    if value is None:
        return None
    s = str(value).strip().replace("−", "-")
    if s == "" or s.lower() in {"nan", "none"}:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    s = s.replace("$", "").replace(",", "").replace(" ", "")
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    c = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -c if neg else c


def dollars_to_cents(x) -> int:
    """Convert a UI number (float/int/Decimal dollars) to integer cents."""
    if x is None:
        return 0
    c = to_cents(str(x))
    return c if c is not None else 0


def round_to_dollar(cents: int) -> int:
    """Whole-dollar rounding the IRS way: drop amounts under 50 cents, raise 50-99 cents (half away from zero)."""
    return int((Decimal(int(cents)) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fmt_money(cents: int) -> str:
    c = int(cents)
    sign = "-" if c < 0 else ""
    return f"{sign}${abs(c) / 100:,.2f}"


def fmt_whole(dollars: int) -> str:
    d = int(dollars)
    sign = "-" if d < 0 else ""
    return f"{sign}${abs(d):,}"


def parse_line_code(value) -> str:
    """Return the line code before the first ' - ' (e.g. '11b'), '' if blank, INVALID_CODE if unrecognizable."""
    s = str(value or "").strip()
    if s == "":
        return ""
    head = s.split(" - ", 1)[0].strip().lower()
    if re.fullmatch(r"\d{1,2}[a-z]?", head):
        return head
    m = re.match(r"^(\d{1,2}[a-z]?)(?=$|[\s:.\-–—])", s.lower())
    return m.group(1) if m else INVALID_CODE


def _numeric_part(code: str) -> str:
    m = re.match(r"^(\d+)", code or "")
    return m.group(1) if m else ""


def map_revenue_990_to_ez(code: str) -> str:
    if not code or code == INVALID_CODE:
        return ""
    if code in REVENUE_990_TO_EZ:
        return REVENUE_990_TO_EZ[code]
    num = _numeric_part(code)
    if num != "1" and num in REVENUE_990_TO_EZ:  # e.g. '8a' -> '8'; line 1 needs its letter
        return REVENUE_990_TO_EZ[num]
    return ""


def map_expense_990_to_ez(code: str) -> str:
    if not code or code == INVALID_CODE:
        return ""
    if code in EXPENSE_990_TO_EZ:
        return EXPENSE_990_TO_EZ[code]
    num = _numeric_part(code)
    return EXPENSE_990_TO_EZ.get(num, "")


def norm_label(s) -> str:
    """Normalize a label for matching: lower-case, unify dashes and spacing."""
    s = str(s or "").strip().lower().replace("–", "-").replace("—", "-")
    s = re.sub(r"\s*-\s*", "-", s)
    return re.sub(r"\s+", " ", s)


def to_990ez_line(rev_code: str, exp_code: str, labels: Iterable[str]) -> str:
    """Same rules as Tool 1's to_990ez_line: revenue map, else expense map with label overrides."""
    if rev_code and rev_code != INVALID_CODE:
        return map_revenue_990_to_ez(rev_code)
    if exp_code and exp_code != INVALID_CODE:
        ez = map_expense_990_to_ez(exp_code)
        if not ez:
            return ""
        nl = [norm_label(x) for x in labels if str(x or "").strip()]
        if any(x.startswith(FUNDRAISING_EVENT_PREFIX) for x in nl) and not any(
                FUNDRAISING_MARKETING_MARKER in x for x in nl):
            return "6c"
        if any(k in x for x in nl for k in POSTAGE_KEYWORDS):
            return "15"
        return ez
    return ""


def infer_program_service(texts: Iterable[str]) -> str:
    blob = " ".join(str(t or "").lower() for t in texts)
    for keywords, name in PROGRAM_SERVICE_INFERENCE_RULES:
        if any(k in blob for k in keywords):
            return name
    return DEFAULT_PROGRAM_SERVICE


_DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%d-%b-%Y", "%b %d, %Y", "%Y-%m-%d %H:%M:%S"]


def parse_date(value) -> Optional[dt.date]:
    s = str(value or "").strip()
    if not s:
        return None
    for f in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            continue
    try:
        ts = pd.to_datetime(s, errors="coerce")
        return None if pd.isna(ts) else ts.date()
    except Exception:
        return None


def coerce_bool(value) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def nec_threshold_cents(tax_year: int) -> Tuple[int, str]:
    """1099-NEC reporting threshold for payments made in tax_year, plus a note."""
    if tax_year <= 2025:
        return NEC_THRESHOLD_THROUGH_2025 * 100, "$600 threshold (payments through 2025)."
    if tax_year in NEC_THRESHOLDS_BY_YEAR:
        return NEC_THRESHOLDS_BY_YEAR[tax_year] * 100, f"${NEC_THRESHOLDS_BY_YEAR[tax_year]:,} threshold for {tax_year} payments."
    latest = max(NEC_THRESHOLDS_BY_YEAR)
    amt = NEC_THRESHOLDS_BY_YEAR[latest]
    return amt * 100, (f"No published threshold for {tax_year} in this app; using the {latest} amount "
                       f"(${amt:,}). Update NEC_THRESHOLDS_BY_YEAR with the inflation-adjusted figure.")


def nec_due_date(tax_year: int) -> dt.date:
    """1099-NEC due to recipients and IRS: January 31 of the following year, next business day if a weekend."""
    d = dt.date(tax_year + 1, 1, 31)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def split_recipient_note(text: str) -> Tuple[str, str]:
    """Split 'Name (relationship note)' / 'Name — note' / 'Name; note' into (name, note)."""
    s = str(text or "").strip()
    if not s:
        return "", ""
    m = re.match(r"^(.*?)\s*\((.*)\)\s*$", s)
    if m and m.group(1):
        return m.group(1).strip(), m.group(2).strip()
    for sep in (" — ", " – ", " - ", "; "):
        if sep in s:
            a, b = s.split(sep, 1)
            return a.strip(), b.strip()
    return s, ""


def _months_str(months: Iterable[int]) -> str:
    ms = sorted({int(m) for m in months if m and 1 <= int(m) <= 12})
    return ", ".join(MONTH_ABBR[m] for m in ms)


# =============================================================================
# INGEST — read, legacy conversion, duplicate months, normalization
# =============================================================================

@dataclass
class LoadedFile:
    name: str
    df: pd.DataFrame
    is_legacy: bool
    year_months: List[Tuple[int, int]]
    error: str = ""
    missing_columns: List[str] = field(default_factory=list)
    encoding_note: str = ""


def read_monthly_csv(data: bytes, filename: str) -> LoadedFile:
    """Read one Tool 1 CSV (current or legacy) into the current column layout. Pure."""
    text, enc_note = None, ""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            if enc != "utf-8-sig":
                enc_note = f"Read with {enc} encoding (not UTF-8); check en-dashes in labels."
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return LoadedFile(filename, pd.DataFrame(columns=EXPORT_COLUMNS), False, [], error="Could not decode file.")
    try:
        raw = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    except Exception as e:  # noqa: BLE001
        return LoadedFile(filename, pd.DataFrame(columns=EXPORT_COLUMNS), False, [], error=f"Could not read CSV: {e}")
    raw.columns = [str(c).strip() for c in raw.columns]
    missing_core = [c for c in CORE_REQUIRED_COLUMNS if c not in raw.columns]
    if missing_core:
        return LoadedFile(filename, pd.DataFrame(columns=EXPORT_COLUMNS), False, [],
                          error=f"Missing required column(s): {', '.join(missing_core)}")

    is_legacy = ("Form 990-EZ Line" not in raw.columns) or ("IRS Category (1023)" in raw.columns)

    # Keep the 1023 category only as an internal helper for the legacy grant fix, then drop 1023 columns.
    cat = pd.Series([""] * len(raw), index=raw.index, dtype=object)
    if "IRS Category (1023)" in raw.columns:
        cat = raw["IRS Category (1023)"].map(lambda s: _numeric_part(str(s).strip()))
    if "IRS Category Code (1023)" in raw.columns:
        code = raw["IRS Category Code (1023)"].map(lambda s: _numeric_part(str(s).strip()))
        cat = cat.where(cat != "", code)
    raw = raw.drop(columns=[c for c in LEGACY_1023_COLUMNS if c in raw.columns])

    missing = [c for c in CURRENT_COLUMNS if c not in raw.columns]
    for c in missing:
        raw[c] = ""
    df = raw[CURRENT_COLUMNS].copy()
    for c in CURRENT_COLUMNS:
        df[c] = df[c].astype(str).str.strip()
    df["Source File"] = filename
    df["Legacy Month"] = "Yes" if is_legacy else "No"
    df["Tool 2 Notes"] = ""
    df["_cat1023"] = cat.astype(str).values

    yms = []
    y = pd.to_numeric(df["Year"], errors="coerce")
    m = pd.to_numeric(df["Month"], errors="coerce")
    for yy, mm in sorted({(int(a), int(b)) for a, b in zip(y, m) if pd.notna(a) and pd.notna(b)}):
        yms.append((yy, mm))
    return LoadedFile(filename, df, is_legacy, yms,
                      missing_columns=[c for c in missing if not (is_legacy and c in LEGACY_MISSING_COLUMNS)],
                      encoding_note=enc_note)


def find_duplicate_months(files: List[LoadedFile]) -> Dict[Tuple[int, int], List[str]]:
    seen: Dict[Tuple[int, int], List[str]] = {}
    for f in files:
        for ym in f.year_months:
            seen.setdefault(ym, []).append(f.name)
    return {k: v for k, v in seen.items() if len(v) > 1}


def combine_files(files: List[LoadedFile], keep: Optional[Dict[Tuple[int, int], str]] = None
                  ) -> Tuple[pd.DataFrame, List[Tuple[int, int]]]:
    """Concatenate files; for duplicated months keep only the chosen file's rows.

    Returns (combined_df, unresolved_duplicate_months)."""
    keep = keep or {}
    dups = find_duplicate_months(files)
    unresolved = [ym for ym in dups if keep.get(ym) not in dups[ym]]
    parts = []
    for f in files:
        if f.error or f.df.empty:
            continue
        d = f.df
        y = pd.to_numeric(d["Year"], errors="coerce")
        m = pd.to_numeric(d["Month"], errors="coerce")
        drop = pd.Series(False, index=d.index)
        for ym, names in dups.items():
            if f.name in names and keep.get(ym) in names and keep[ym] != f.name:
                drop |= (y == ym[0]) & (m == ym[1])
        parts.append(d[~drop])
    if not parts:
        return pd.DataFrame(columns=EXPORT_COLUMNS + ["_cat1023"]), unresolved
    return pd.concat(parts, ignore_index=True), unresolved


def prepare_transactions(df: pd.DataFrame) -> pd.DataFrame:
    """Parse amounts/dates/codes, apply legacy conversions, derive 990-EZ lines. Pure."""
    df = df.copy().reset_index(drop=True)
    n = len(df)
    notes: List[List[str]] = [[] for _ in range(n)]
    if "_cat1023" not in df.columns:
        df["_cat1023"] = ""
    for c in EXPORT_COLUMNS:
        if c not in df.columns:
            df[c] = ""

    y = pd.to_numeric(df["Year"], errors="coerce")
    m = pd.to_numeric(df["Month"], errors="coerce")
    ok = y.notna() & m.notna() & (y % 1 == 0) & (m % 1 == 0) & m.between(1, 12)
    df["_ym_ok"] = ok.values
    df["_year"] = y.where(ok, 0).astype(int).values
    df["_month"] = m.where(ok, 0).astype(int).values

    cents = [to_cents(v) for v in df["Amount"]]
    df["_amount_ok"] = [c is not None for c in cents]
    df["_cents"] = [c if c is not None else 0 for c in cents]

    dates = [parse_date(v) for v in df["Date"]]
    df["_date_ok"] = [d is not None for d in dates]
    df["_date_in_month"] = [bool(d and okk and d.year == yy and d.month == mm)
                            for d, okk, yy, mm in zip(dates, df["_ym_ok"], df["_year"], df["_month"])]

    df["_legacy"] = df["Legacy Month"].eq("Yes")
    df["_rev990"] = df["Form 990 Revenue Line"].map(parse_line_code)
    df["_exp990"] = df["Form 990 Expense Line"].map(parse_line_code)
    df["_nfi"] = df["Needs Further Investigation"].map(coerce_bool)
    df["_sponsorship"] = df["Potential Sponsorship"].map(coerce_bool)
    for c in LABEL_COLUMNS:
        df["_n:" + c] = df[c].map(norm_label)

    # Legacy fix: grants paid (1023 category 15) left with a blank expense line.
    df["_legacy_grant_fix"] = False
    fix = (df["_legacy"] & (df["_cents"] < 0) & (df["_exp990"] == "") & (df["_rev990"] == "")
           & (df["_cat1023"].astype(str) == LEGACY_GRANT_1023_CATEGORY))
    for i in df.index[fix]:
        df.at[i, "Form 990 Expense Line"] = LEGACY_GRANT_990_EXPENSE_LINE
        df.at[i, "_exp990"] = "2"
        df.at[i, "_legacy_grant_fix"] = True
        notes[i].append("Legacy grant (old Tool 1 category 15): Form 990 expense line set to 2")

    # 990-EZ line: legacy -> derive; current -> use Tool 1's value (derive only if blank, flag differences)
    ez_out, derived_current, mismatch = [], [], []
    given = df["Form 990-EZ Line"].map(parse_line_code)
    for i in range(n):
        labels = [df.at[i, c] for c in LABEL_COLUMNS]
        derived = to_990ez_line(df.at[i, "_rev990"], df.at[i, "_exp990"], labels)
        dc, mm_ = False, False
        if df.at[i, "_legacy"]:
            ez = derived
            if derived:
                df.at[i, "Form 990-EZ Line"] = f"{derived} - {EZ_SHORT_LABELS.get(derived, '')}"
                notes[i].append("990-EZ line derived from Form 990 line (legacy month)")
        else:
            ez = given[i]
            if ez == "" and derived:
                ez, dc = derived, True
                df.at[i, "Form 990-EZ Line"] = f"{derived} - {EZ_SHORT_LABELS.get(derived, '')}"
                notes[i].append("990-EZ line blank in Tool 1 file; derived from Form 990 line")
            elif ez and derived and ez != derived:
                mm_ = True
                notes[i].append(f"Tool 1 990-EZ line {ez} differs from mapping ({derived}); Tool 1 value used")
        ez_out.append(ez)
        derived_current.append(dc)
        mismatch.append(mm_)
    df["_ez"] = ez_out
    df["_ez_derived_current"] = derived_current
    df["_ez_mismatch"] = mismatch

    df["_on_rev_line"] = df["_ez"].isin(EZ_REVENUE_LINES)
    df["_on_exp_line"] = df["_ez"].isin(EZ_EXPENSE_LINES)
    df["_expense_type"] = df["_on_exp_line"] | (~df["_on_rev_line"] & (df["_cents"] < 0))
    # Amount as reported on the form: revenue lines = deposit amount; expense lines = withdrawal amount.
    # Signed so refunds/chargebacks net against their line (and Part II reconciles to cash).
    df["_report_cents"] = [-c if e else c for c, e in zip(df["_cents"], df["_expense_type"])]

    df["Form 990 Functional Category"] = df["Form 990 Functional Category"].astype(str).str.strip()
    df["_program"] = df["_expense_type"] & df["Form 990 Functional Category"].eq("Program")

    # Legacy: infer Program Service (Part III) for Program expenses.
    df["_ps_inferred"] = False
    infer = df["_legacy"] & df["_program"] & (df["Program Service (Part III)"].str.strip() == "")
    for i in df.index[infer]:
        name = infer_program_service([df.at[i, c] for c in LABEL_COLUMNS] + [df.at[i, "Member/Event Label"]])
        df.at[i, "Program Service (Part III)"] = name
        df.at[i, "_ps_inferred"] = True
        notes[i].append(f"Program service inferred: {name}")

    df["_label990"] = df["Itemization Label (990)"].astype(str).str.strip()
    lbl = df["_label990"].where(df["_label990"] != "", df["Itemization Label (Common)"].astype(str).str.strip())
    df["_label_any"] = lbl.where(lbl != "", "(no label)")
    df["Tool 2 Notes"] = [
        "; ".join([x for x in [str(prev).strip()] if x] + nn)
        for prev, nn in zip(df["Tool 2 Notes"], notes)
    ]
    return df


def has_label(df: pd.DataFrame, label: str) -> pd.Series:
    target = norm_label(label)
    mask = pd.Series(False, index=df.index)
    for c in LABEL_COLUMNS:
        mask |= df["_n:" + c] == target
    return mask


def detect_tax_years(df: pd.DataFrame) -> List[int]:
    return sorted({int(y) for y, ok in zip(df["_year"], df["_ym_ok"]) if ok})


def month_coverage(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for mth in range(1, 13):
        sub = df[df["_ym_ok"] & (df["_month"] == mth)]
        dep = int(sub.loc[sub["_cents"] > 0, "_cents"].sum())
        wd = int(-sub.loc[sub["_cents"] < 0, "_cents"].sum())
        rows.append({
            "Month": f"{mth:02d} {MONTH_ABBR[mth]}",
            "Status": "Present" if len(sub) else "MISSING",
            "Rows": len(sub),
            "Deposits": dep / 100,
            "Withdrawals": wd / 100,
            "Net": (dep - wd) / 100,
            "Legacy": ("Yes" if sub["_legacy"].any() else "No") if len(sub) else "",
            "Source file": ", ".join(sorted(sub["Source File"].unique())) if len(sub) else "",
        })
    return pd.DataFrame(rows)


# =============================================================================
# REPORT INPUTS AND OUTPUT STRUCTURES
# =============================================================================

@dataclass
class ReportInputs:
    ticket_splits: Dict[str, int] = field(default_factory=dict)      # 6b label -> contribution cents
    line_5b: int = 0                                                  # cents
    line_7b: int = 0                                                  # cents
    bank_accounts: List[Dict] = field(default_factory=list)           # {"Account", "boy", "eoy"} cents
    line_23: Tuple[int, int] = (0, 0)
    line_24: Tuple[int, int] = (0, 0)
    line_26: Tuple[int, int] = (0, 0)
    line_24_description: str = ""
    line_26_description: str = ""
    line_19_override: Optional[int] = None                            # cents; None -> Part II line 27(A)
    line_20: int = 0
    line_20_explanation: str = ""
    prior_year_line_21: Optional[int] = None                          # cents; for the check only
    primary_purpose: str = ""
    program_descriptions: Dict[str, str] = field(default_factory=dict)
    program_foreign: Dict[str, bool] = field(default_factory=dict)
    grantee_details: Dict[str, Dict[str, str]] = field(default_factory=dict)  # recipient -> {Type, Address, Relationship}


@dataclass
class Check:
    severity: str
    area: str
    title: str
    count: int = 0
    amount_cents: int = 0
    months: str = ""
    detail: str = ""
    row_ids: List[int] = field(default_factory=list)


@dataclass
class AnnualReport:
    tax_year: int
    title: str
    part1_cents: Dict[str, int]
    part1_dollars: Dict[str, int]
    paren_6b_cents: int
    paren_6b_dollars: int
    part2_cents: Dict[str, Tuple[int, int]]
    part2_dollars: Dict[str, Tuple[int, int]]
    part3_lines: pd.DataFrame
    part3_programs: pd.DataFrame
    primary_purpose: str
    entry_heading: pd.DataFrame
    entry_part1: pd.DataFrame
    entry_part2: pd.DataFrame
    entry_part3: pd.DataFrame
    entry_other: pd.DataFrame
    part1_detail: pd.DataFrame
    monthly_trend: pd.DataFrame
    functional_totals: pd.DataFrame
    functional_by_line: pd.DataFrame
    form990_line_detail: pd.DataFrame
    ticket_split_table: pd.DataFrame
    sched_o_line8: pd.DataFrame
    sched_o_line10: pd.DataFrame
    sched_o_grantees_over: pd.DataFrame
    sched_o_line16: pd.DataFrame
    sched_o_text: Dict[str, str]
    sched_b: pd.DataFrame
    sched_b_thresholds: Dict[str, int]
    sched_g: pd.DataFrame
    sched_a: pd.DataFrame
    ubi: Dict[str, int]
    nec: pd.DataFrame
    nec_info: Dict[str, str]
    eligibility: pd.DataFrame
    coverage: pd.DataFrame
    checks: List[Check]
    transactions: pd.DataFrame


# =============================================================================
# CALCULATIONS — Part I, II, III
# =============================================================================

def compute_part_i(e: Dict[str, int]) -> Dict[str, int]:
    """Compute the form's total lines from entry lines (any unit: cents or whole dollars)."""
    r = {k: int(e.get(k, 0)) for k in EZ_ENTRY_LINES}
    r["5c"] = r["5a"] - r["5b"]
    r["6d"] = r["6a"] + r["6b"] - r["6c"]
    r["7c"] = r["7a"] - r["7b"]
    r["9"] = r["1"] + r["2"] + r["3"] + r["4"] + r["5c"] + r["6d"] + r["7c"] + r["8"]
    r["17"] = sum(r[k] for k in EZ_LINE17_LINES)          # 6c excluded
    r["18"] = r["9"] - r["17"]
    r["21"] = r["18"] + r["19"] + r["20"]
    r["L"] = r["9"] + r["5b"] + r["6c"] + r["7b"]
    return r


def compute_part_ii(v: Dict[str, Tuple[int, int]]) -> Dict[str, Tuple[int, int]]:
    out = {k: (int(v.get(k, (0, 0))[0]), int(v.get(k, (0, 0))[1])) for k in ["22", "23", "24", "26"]}
    out["25"] = tuple(out["22"][i] + out["23"][i] + out["24"][i] for i in (0, 1))
    out["27"] = tuple(out["25"][i] - out["26"][i] for i in (0, 1))
    return out


def line_totals_from_data(df: pd.DataFrame) -> Dict[str, int]:
    usable = df[df["_amount_ok"]]
    out = {}
    for code in EZ_REVENUE_LINES + EZ_EXPENSE_LINES:
        out[code] = int(usable.loc[usable["_ez"] == code, "_report_cents"].sum())
    return out


def event_income_by_label(df: pd.DataFrame) -> pd.DataFrame:
    """Line 6b income grouped by label, with Tool 1's per-ticket value notes (Event Purpose)."""
    sub = df[df["_amount_ok"] & (df["_ez"] == "6b")]
    rows = []
    for label, g in sub.groupby("_label_any", sort=True):
        notes = sorted({s for s in g["Event Purpose"].astype(str).str.strip() if s})
        rows.append({"Label": label, "Rows": len(g), "Line 6b gross (cents)": int(g["_report_cents"].sum()),
                     "Event Purpose notes": " | ".join(notes)})
    return pd.DataFrame(rows, columns=["Label", "Rows", "Line 6b gross (cents)", "Event Purpose notes"])


def program_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Program expenses by Program Service (Part III), sorted by expense descending."""
    sub = df[df["_amount_ok"] & df["_program"]].copy()
    sub["_ps"] = sub["Program Service (Part III)"].astype(str).str.strip().replace("", BLANK_PROGRAM_SERVICE)
    rows = []
    for name, g in sub.groupby("_ps"):
        rows.append({"Program service": name,
                     "Expenses (cents)": int(g["_report_cents"].sum()),
                     "Grants (cents)": int(g.loc[g["_ez"] == "10", "_report_cents"].sum()),
                     "Rows": len(g)})
    out = pd.DataFrame(rows, columns=["Program service", "Expenses (cents)", "Grants (cents)", "Rows"])
    if out.empty:
        return out
    out["_blank"] = out["Program service"].eq(BLANK_PROGRAM_SERVICE)
    out = out.sort_values(["_blank", "Expenses (cents)", "Program service"], ascending=[True, False, True])
    return out.drop(columns="_blank").reset_index(drop=True)


def grant_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Line 10 grants aggregated by Grant Recipient for the year."""
    sub = df[df["_amount_ok"] & (df["_ez"] == "10")].copy()
    sub["_rcpt"] = sub["Grant Recipient"].astype(str).str.strip().replace("", "(no recipient)")
    rows = []
    for rcpt, g in sub.groupby("_rcpt"):
        name, note = split_recipient_note(rcpt) if rcpt != "(no recipient)" else (rcpt, "")
        progs = sorted({p for p in g["Program Service (Part III)"].astype(str).str.strip() if p})
        labels = sorted({p for p in g["_label_any"] if p})
        rows.append({"Grant Recipient": rcpt, "Name": name, "Tool 1 note": note,
                     "Class of activity": "; ".join(progs) or "; ".join(labels),
                     "Labels": "; ".join(labels),
                     "Amount (cents)": int(g["_report_cents"].sum()),
                     "Payments": len(g), "Months": _months_str(g["_month"]),
                     "Legacy rows": int(g["_legacy"].sum())})
    out = pd.DataFrame(rows, columns=["Grant Recipient", "Name", "Tool 1 note", "Class of activity", "Labels",
                                      "Amount (cents)", "Payments", "Months", "Legacy rows"])
    return out.sort_values("Amount (cents)", ascending=False).reset_index(drop=True)


def line1_by_sponsor(df: pd.DataFrame) -> pd.DataFrame:
    """Line 1 contributions with a Sponsor Name, totaled per sponsor."""
    sub = df[(df["_ez"] == "1") & (df["Sponsor Name"].str.strip() != "")]
    out = [{"Sponsor": k, "Amount (cents)": int(g["_report_cents"].sum())} for k, g in sub.groupby("Sponsor Name")]
    return pd.DataFrame(out, columns=["Sponsor", "Amount (cents)"])


def _c2d(c) -> float:
    return int(c) / 100


def build_report(df: pd.DataFrame, inputs: ReportInputs, tax_year: int,
                 pre_checks: Optional[List[Check]] = None) -> AnnualReport:
    """Build every number, schedule and check from prepared transactions + manual inputs. Pure."""
    checks: List[Check] = list(pre_checks or [])
    df = df.copy()
    usable = df[df["_amount_ok"] & df["_ym_ok"]]

    def add_rows(sev, area, title, rows: pd.DataFrame, detail="", amount=None):
        if len(rows) == 0:
            return
        checks.append(Check(sev, area, title, len(rows),
                            int(rows["_cents"].abs().sum()) if amount is None else int(amount),
                            _months_str(rows["_month"]), detail, [int(i) for i in rows.index]))

    def add(sev, area, title, count=0, amount=0, months="", detail=""):
        checks.append(Check(sev, area, title, int(count), int(amount), months, detail))

    # ---------------- Part I entry values (cents) ----------------
    tagged = line_totals_from_data(usable)
    events = event_income_by_label(usable)
    split_total = 0
    split_rows = []
    for _, r in events.iterrows():
        s = int(inputs.ticket_splits.get(r["Label"], 0) or 0)
        split_total += s
        split_rows.append({"Label": r["Label"], "Rows": r["Rows"],
                           "Line 6b gross": _c2d(r["Line 6b gross (cents)"]),
                           "Contribution portion moved to line 1": _c2d(s),
                           "Remaining on line 6b": _c2d(r["Line 6b gross (cents)"] - s),
                           "Event Purpose notes": r["Event Purpose notes"]})
        if s > r["Line 6b gross (cents)"]:
            add(SEV_BLOCKER, "Part I", f"Ticket split for '{r['Label']}' exceeds its line 6b income",
                1, s - r["Line 6b gross (cents)"])
        if s < 0:
            add(SEV_BLOCKER, "Part I", f"Ticket split for '{r['Label']}' is negative", 1, abs(s))
        if s == 0 and r["Line 6b gross (cents)"] > 0:
            add(SEV_REVIEW, "Part I",
                f"No contribution portion entered for '{r['Label']}' — confirm attendees paid no more than the value received",
                int(r["Rows"]), int(r["Line 6b gross (cents)"]),
                detail="Amount paid above the value of the benefit (per Event Purpose notes) belongs on line 1.")
    for lbl in inputs.ticket_splits:
        if inputs.ticket_splits[lbl] and lbl not in set(events["Label"]):
            add(SEV_BLOCKER, "Part I", f"Ticket split entered for '{lbl}', which has no line 6b income", 1,
                inputs.ticket_splits[lbl])
    ticket_split_table = pd.DataFrame(split_rows, columns=["Label", "Rows", "Line 6b gross",
                                                           "Contribution portion moved to line 1",
                                                           "Remaining on line 6b", "Event Purpose notes"])

    paren_rows = usable[(usable["_rev990"] == CONTRIBUTION_EVENT_990_CODE) & ~usable["_expense_type"]]
    paren_cents = int(paren_rows["_report_cents"].sum()) + split_total

    # ---------------- Part II ----------------
    acct_boy = sum(int(a.get("boy", 0) or 0) for a in inputs.bank_accounts)
    acct_eoy = sum(int(a.get("eoy", 0) or 0) for a in inputs.bank_accounts)
    p2_in = {"22": (acct_boy, acct_eoy), "23": tuple(inputs.line_23),
             "24": tuple(inputs.line_24), "26": tuple(inputs.line_26)}
    p2c = compute_part_ii(p2_in)
    p2d = compute_part_ii({k: (round_to_dollar(v[0]), round_to_dollar(v[1])) for k, v in p2_in.items()})

    entries = dict(tagged)
    entries["1"] = tagged["1"] + split_total
    entries["6b"] = tagged["6b"] - split_total
    entries["5b"] = int(inputs.line_5b)
    entries["7b"] = int(inputs.line_7b)
    entries["19"] = int(inputs.line_19_override) if inputs.line_19_override is not None else p2c["27"][0]
    entries["20"] = int(inputs.line_20)
    p1c = compute_part_i(entries)

    entries_d = {k: round_to_dollar(entries[k]) for k in EZ_ENTRY_LINES}
    if inputs.line_19_override is None:
        entries_d["19"] = p2d["27"][0]
    p1d = compute_part_i(entries_d)
    paren_d = round_to_dollar(paren_cents)

    # ---------------- Part III ----------------
    progs = program_summary(usable)
    named = progs[progs["Program service"] != BLANK_PROGRAM_SERVICE] if not progs.empty else progs
    top = named.head(3) if not named.empty else named
    others = progs[~progs["Program service"].isin(set(top["Program service"]))] if not progs.empty else progs
    p3_rows = []
    for line, (_, r) in zip(PART_III_TOP_LINES, top.iterrows()):
        name = r["Program service"]
        p3_rows.append({"Line": line, "Program service": name,
                        "Description": inputs.program_descriptions.get(name, ""),
                        "Grants (cents)": int(r["Grants (cents)"]),
                        "Foreign grants": "Yes" if inputs.program_foreign.get(name, False) else "No",
                        "Expenses (cents)": int(r["Expenses (cents)"])})
    for line in PART_III_TOP_LINES[len(p3_rows):]:
        p3_rows.append({"Line": line, "Program service": "", "Description": "", "Grants (cents)": 0,
                        "Foreign grants": "No", "Expenses (cents)": 0})
    other_names = list(others["Program service"]) if not others.empty else []
    p3_rows.append({"Line": "31", "Program service": "; ".join(other_names),
                    "Description": inputs.program_descriptions.get("__other__", ""),
                    "Grants (cents)": int(others["Grants (cents)"].sum()) if not others.empty else 0,
                    "Foreign grants": "Yes" if any(inputs.program_foreign.get(nm, False) for nm in other_names) else "No",
                    "Expenses (cents)": int(others["Expenses (cents)"].sum()) if not others.empty else 0})
    part3 = pd.DataFrame(p3_rows)
    part3["Grants ($)"] = part3["Grants (cents)"].map(round_to_dollar)
    part3["Expenses ($)"] = part3["Expenses (cents)"].map(round_to_dollar)
    line32_c = int(part3["Expenses (cents)"].sum())
    line32_d = int(part3["Expenses ($)"].sum())
    part3 = pd.concat([part3, pd.DataFrame([{
        "Line": "32", "Program service": "Total program service expenses", "Description": "",
        "Grants (cents)": int(part3["Grants (cents)"].sum()), "Foreign grants": "",
        "Expenses (cents)": line32_c, "Grants ($)": int(part3["Grants ($)"].sum()), "Expenses ($)": line32_d}])],
        ignore_index=True)

    # ---------------- Entry sheet tables ----------------
    e1 = []
    for code in [c for c in PART_I_ORDER if c != "L"]:  # Item L sits in the heading, above Part I
        if code == "6a":
            e1.append({"Line": "6", "Description": EZ_LINE_LABELS["6"], "Amount ($)": None, "Source": ""})
        desc = EZ_LINE_LABELS[code]
        if code == "6b":
            desc = desc.replace("{paren}", f"{paren_d:,}")
        e1.append({"Line": code, "Description": desc, "Amount ($)": p1d[code],
                   "Source": ("computed" if code in EZ_COMPUTED_LINES else
                              "manual input" if code in EZ_MANUAL_LINES else "bank data")})
        if code == "6b":
            e1.append({"Line": "6b ( )", "Description": LINE_6B_PAREN_LABEL, "Amount ($)": paren_d,
                       "Source": "bank data + ticket split"})
    entry_part1 = pd.DataFrame(e1, dtype=object)
    n_b = int(line1_by_sponsor(usable)["Amount (cents)"].ge(SCHEDULE_B_GENERAL_THRESHOLD * 100).sum())
    entry_heading = pd.DataFrame([
        {"Item": "G", "Form text": HEADING_LABELS["G"], "Entry": ORG_ACCOUNTING_METHOD},
        {"Item": "H", "Form text": HEADING_LABELS["H"],
         "Entry": (f"Leave unchecked — Schedule B required ({n_b} contributor(s) of $5,000 or more)" if n_b else
                   "Check the box — no contributor reached $5,000 (CPA to confirm)")},
        {"Item": "J", "Form text": HEADING_LABELS["J"], "Entry": ORG_EXEMPT_STATUS},
        {"Item": "L", "Form text": HEADING_LABELS["L"], "Entry": fmt_whole(p1d["L"])},
    ])
    entry_part2 = pd.DataFrame([{"Line": k, "Description": PART_II_LABELS[k],
                                 "(A) Beginning of year ($)": p2d[k][0], "(B) End of year ($)": p2d[k][1]}
                                for k in PART_II_ORDER])
    entry_part3 = pd.DataFrame(
        [{"Line": "Purpose", "Program service": PART_III_PURPOSE_LABEL, "Description": inputs.primary_purpose,
          "Grants ($)": None, "Foreign grants": "", "Expenses ($)": None}] +
        [{"Line": r["Line"], "Program service": r["Program service"], "Description": r["Description"],
          "Grants ($)": r["Grants ($)"], "Foreign grants": r["Foreign grants"], "Expenses ($)": r["Expenses ($)"]}
         for _, r in part3.iterrows()])

    # ---------------- Part I detail (cents) ----------------
    det = []
    for code in PART_I_ORDER:
        det.append({"Line": code, "Description": EZ_LINE_LABELS[code].replace("{paren}", "___"),
                    "Detail": "LINE TOTAL", "Rows": None, "Amount (cents)": _c2d(p1c[code]),
                    "Whole-dollar entry": p1d[code]})
        if code in EZ_REVENUE_LINES + EZ_EXPENSE_LINES:
            sub = usable[usable["_ez"] == code]
            for lbl, g in sorted(sub.groupby("_label_any"), key=lambda kv: -abs(kv[1]["_report_cents"].sum())):
                det.append({"Line": code, "Description": "", "Detail": lbl, "Rows": len(g),
                            "Amount (cents)": _c2d(g["_report_cents"].sum()), "Whole-dollar entry": None})
            if code in ("1", "6b"):
                for _, r in ticket_split_table.iterrows():
                    amt = r["Contribution portion moved to line 1"]
                    if amt:
                        det.append({"Line": code, "Description": "",
                                    "Detail": f"Ticket split: {r['Label']} ({'to' if code == '1' else 'from'} line 1)",
                                    "Rows": None, "Amount (cents)": amt if code == "1" else -amt,
                                    "Whole-dollar entry": None})
        elif code in EZ_MANUAL_LINES:
            src = "Manual input" if not (code == "19" and inputs.line_19_override is None) else "Part II line 27(A)"
            det.append({"Line": code, "Description": "", "Detail": src, "Rows": None,
                        "Amount (cents)": _c2d(p1c[code]), "Whole-dollar entry": None})
        if code == "6b":
            det.append({"Line": "6b ( )", "Description": LINE_6B_PAREN_LABEL, "Detail": "LINE TOTAL", "Rows": None,
                        "Amount (cents)": _c2d(paren_cents), "Whole-dollar entry": paren_d})
            det.append({"Line": "6b ( )", "Description": "", "Detail": "Form 990 revenue line 1c rows",
                        "Rows": len(paren_rows), "Amount (cents)": _c2d(paren_rows["_report_cents"].sum()),
                        "Whole-dollar entry": None})
            if split_total:
                det.append({"Line": "6b ( )", "Description": "", "Detail": "Ticket-split contributions",
                            "Rows": None, "Amount (cents)": _c2d(split_total), "Whole-dollar entry": None})
    part1_detail = pd.DataFrame(det, dtype=object)

    # ---------------- Monthly trend ----------------
    trend_rows = []
    month_cols = [MONTH_ABBR[i] for i in range(1, 13)]
    order = EZ_REVENUE_LINES + EZ_EXPENSE_LINES
    for code in order + ["(none)"]:
        sub = usable[(usable["_ez"] == code)] if code != "(none)" else usable[~usable["_ez"].isin(order)]
        if code == "(none)" and sub.empty:
            continue
        row = {"Line": code, "Description": EZ_SHORT_LABELS.get(code, "Not on any Part I line")}
        for i in range(1, 13):
            row[MONTH_ABBR[i]] = _c2d(sub.loc[sub["_month"] == i, "_report_cents"].sum())
        row["Annual total"] = _c2d(sub["_report_cents"].sum())
        trend_rows.append(row)
    net = {"Line": "Net", "Description": "Net bank activity (deposits − withdrawals)"}
    for i in range(1, 13):
        net[MONTH_ABBR[i]] = _c2d(usable.loc[usable["_month"] == i, "_cents"].sum())
    net["Annual total"] = _c2d(usable["_cents"].sum())
    trend_rows.append(net)
    monthly_trend = pd.DataFrame(trend_rows, columns=["Line", "Description"] + month_cols + ["Annual total"])

    # ---------------- Functional expenses / 990 line detail ----------------
    exp = usable[usable["_expense_type"]].copy()
    exp["_fc"] = exp["Form 990 Functional Category"].where(exp["Form 990 Functional Category"] != "", "(blank)")
    fcats = VALID_FUNCTIONAL_CATEGORIES + sorted(set(exp["_fc"]) - set(VALID_FUNCTIONAL_CATEGORIES))
    functional_totals = pd.DataFrame([{"Functional category": fc, "Rows": int((exp["_fc"] == fc).sum()),
                                       "Amount": _c2d(exp.loc[exp["_fc"] == fc, "_report_cents"].sum())}
                                      for fc in fcats] +
                                     [{"Functional category": "Total", "Rows": len(exp),
                                       "Amount": _c2d(exp["_report_cents"].sum())}])
    fbl = []
    for code in EZ_EXPENSE_LINES + ["(none)"]:
        sub = exp[exp["_ez"] == code] if code != "(none)" else exp[~exp["_ez"].isin(EZ_EXPENSE_LINES)]
        if sub.empty:
            continue
        row = {"990-EZ line": code}
        for fc in fcats:
            row[fc] = _c2d(sub.loc[sub["_fc"] == fc, "_report_cents"].sum())
        row["Total"] = _c2d(sub["_report_cents"].sum())
        fbl.append(row)
    functional_by_line = pd.DataFrame(fbl)
    d990 = []
    for kind, col, codecol in (("Revenue", "Form 990 Revenue Line", "_rev990"),
                               ("Expense", "Form 990 Expense Line", "_exp990")):
        sub = usable[(usable[codecol] != "")]
        for line, g in sub.groupby(col):
            d990.append({"Type": kind, "Form 990 line": line, "Rows": len(g),
                         "990-EZ line(s)": ", ".join(sorted(set(g["_ez"]) - {""})),
                         "Amount": _c2d(g["_report_cents"].sum())})
    form990_line_detail = pd.DataFrame(d990, columns=["Type", "Form 990 line", "Rows", "990-EZ line(s)", "Amount"])

    # ---------------- Schedule O ----------------
    def by_label(code):
        sub = usable[usable["_ez"] == code].copy()
        sub["_l"] = sub["_label990"].where(sub["_label990"] != "", "(no description)")
        out = [{"Description (Itemization Label (990))": l, "Rows": len(g), "Amount": _c2d(g["_report_cents"].sum())}
               for l, g in sub.groupby("_l")]
        t = pd.DataFrame(out, columns=["Description (Itemization Label (990))", "Rows", "Amount"])
        return t.sort_values("Amount", ascending=False).reset_index(drop=True), sub

    sched_o_line8, l8 = by_label("8")
    sched_o_line16, l16 = by_label("16")
    add_rows(SEV_REVIEW, "Schedule O", "Line 8 other revenue with no Itemization Label (990) — '(no description)'",
             l8[l8["_label990"] == ""])
    add_rows(SEV_REVIEW, "Schedule O", "Line 16 other expenses with no Itemization Label (990) — '(no description)'",
             l16[l16["_label990"] == ""])

    grants = grant_summary(usable)
    over = grants[(grants["Amount (cents)"] > GRANT_LISTING_THRESHOLD * 100)
                  & (grants["Grant Recipient"] != "(no recipient)")].copy()
    go_rows = []
    for _, r in over.iterrows():
        d = inputs.grantee_details.get(r["Grant Recipient"], {})
        go_rows.append({"Recipient": r["Name"], "Recipient type": d.get("Type", ""),
                        "Class of activity": r["Class of activity"], "Amount": _c2d(r["Amount (cents)"]),
                        "Address (organizations)": d.get("Address", ""),
                        "Relationship to FAOA insider (individuals)": d.get("Relationship", "") or r["Tool 1 note"],
                        "Months": r["Months"]})
    sched_o_grantees_over = pd.DataFrame(go_rows, columns=["Recipient", "Recipient type", "Class of activity", "Amount",
                                                           "Address (organizations)",
                                                           "Relationship to FAOA insider (individuals)", "Months"])
    sched_o_line10 = grants.assign(Amount=grants["Amount (cents)"].map(_c2d)).drop(columns=["Amount (cents)"])
    grant_rows = usable[usable["_ez"] == "10"]
    blank_rcpt = grant_rows[grant_rows["Grant Recipient"].str.strip() == ""]
    add_rows(SEV_REVIEW, "Schedule O", "Line 10 grants with blank Grant Recipient", blank_rcpt,
             detail="Legacy months have no Grant Recipient column." if blank_rcpt["_legacy"].any() else "")
    for _, r in sched_o_grantees_over.iterrows():
        add(SEV_INFO, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — list in Schedule O",
            1, dollars_to_cents(r["Amount"]), r["Months"])
        if not r["Recipient type"]:
            add(SEV_REVIEW, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — "
                "enter recipient type (and address if an organization, insider relationship if an individual)", 1,
                dollars_to_cents(r["Amount"]), r["Months"])
        elif r["Recipient type"] == "Organization" and not r["Address (organizations)"]:
            add(SEV_REVIEW, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — address missing",
                1, dollars_to_cents(r["Amount"]), r["Months"])

    sched_o_text = {
        "Part I, line 20 (other changes in net assets)": inputs.line_20_explanation,
        "Part II, line 24 (other assets)": inputs.line_24_description,
        "Part II, line 26 (total liabilities)": inputs.line_26_description,
        "Part III, line 31 (other program services)": inputs.program_descriptions.get("__other__", ""),
    }
    if p1d["20"] != 0 and not inputs.line_20_explanation.strip():
        add(SEV_REVIEW, "Schedule O", "Line 20 is not zero — explanation needed in Schedule O", 1, p1c["20"])
    for line, txt, label in (("24", inputs.line_24_description, "other assets"),
                             ("26", inputs.line_26_description, "liabilities")):
        if (p2d[line][0] or p2d[line][1]) and not txt.strip():
            add(SEV_REVIEW, "Schedule O", f"Part II line {line} ({label}) is not zero — describe in Schedule O", 1,
                max(abs(p2c[line][0]), abs(p2c[line][1])))

    # ---------------- Schedule B ----------------
    line1_rows = usable[(usable["_ez"] == "1")]
    sb = []
    for sponsor, g in line1_rows[line1_rows["Sponsor Name"].str.strip() != ""].groupby("Sponsor Name"):
        sb.append({"Contributor (Sponsor Name)": sponsor, "Rows": len(g), "Amount (cents)": int(g["_report_cents"].sum()),
                   "Months": _months_str(g["_month"])})
    sched_b = pd.DataFrame(sb, columns=["Contributor (Sponsor Name)", "Rows", "Amount (cents)", "Months"])
    special_c = max(SCHEDULE_B_GENERAL_THRESHOLD * 100,
                    int((Decimal(p1c["1"]) * SCHEDULE_B_SPECIAL_RULE_PCT).quantize(Decimal("1"), ROUND_HALF_UP)))
    sched_b = sched_b.sort_values("Amount (cents)", ascending=False).reset_index(drop=True)
    sched_b["Amount"] = sched_b["Amount (cents)"].map(_c2d)
    sched_b["≥ $5,000 (general rule)"] = sched_b["Amount (cents)"].map(
        lambda c: "Yes" if c >= SCHEDULE_B_GENERAL_THRESHOLD * 100 else "")
    sched_b["≥ special-rule threshold"] = sched_b["Amount (cents)"].map(lambda c: "Yes" if c >= special_c else "")
    sched_b = sched_b.drop(columns="Amount (cents)")
    for _, r in sched_b[sched_b["≥ $5,000 (general rule)"] == "Yes"].iterrows():
        add(SEV_INFO, "Schedule B", f"Contributor of $5,000 or more: {r['Contributor (Sponsor Name)']}", r["Rows"],
            dollars_to_cents(r["Amount"]), r["Months"])
    add_rows(SEV_REVIEW, "Schedule B", "Line 1 contributions with no Sponsor Name",
             line1_rows[line1_rows["Sponsor Name"].str.strip() == ""])
    if split_total:
        add(SEV_INFO, "Schedule B", "Ticket-split contributions moved to line 1 are not attributed to a contributor",
            0, split_total, detail="Confirm no single attendee's contribution portion reaches the Schedule B threshold.")
    sched_b_thresholds = {"general_cents": SCHEDULE_B_GENERAL_THRESHOLD * 100, "special_cents": special_c,
                          "line1_cents": p1c["1"]}

    # ---------------- Schedule G / A support / 35a / 51 / eligibility ----------------
    g_events = p1c["6b"] + paren_cents
    sched_g = pd.DataFrame([
        {"Test": "Line 6b gross income + contributions from events (6b parenthetical)",
         "Amount": _c2d(g_events), "Threshold": f"more than ${SCHEDULE_G_THRESHOLD:,}",
         "Schedule G required?": "Yes — Part I" if g_events > SCHEDULE_G_THRESHOLD * 100 else "No"},
        {"Test": "Line 6a gaming gross income", "Amount": _c2d(p1c["6a"]),
         "Threshold": f"more than ${SCHEDULE_G_THRESHOLD:,}",
         "Schedule G required?": "Yes — Part III" if p1c["6a"] > SCHEDULE_G_THRESHOLD * 100 else "No"},
    ])
    if g_events > SCHEDULE_G_THRESHOLD * 100:
        add(SEV_REVIEW, "Schedule G", "Fundraising events over $15,000 (6b + event contributions) — attach Schedule G Part I",
            0, g_events)
    if p1c["6a"] > SCHEDULE_G_THRESHOLD * 100:
        add(SEV_REVIEW, "Schedule G", "Gaming over $15,000 — attach Schedule G Part III", 0, p1c["6a"])

    sched_a = pd.DataFrame([
        {"Item": "Line 1 — Contributions, gifts, grants", "Amount (cents)": _c2d(p1c["1"]), "Whole dollars": p1d["1"]},
        {"Item": "Line 2 — Program service revenue", "Amount (cents)": _c2d(p1c["2"]), "Whole dollars": p1d["2"]},
        {"Item": "Line 3 — Membership dues", "Amount (cents)": _c2d(p1c["3"]), "Whole dollars": p1d["3"]},
        {"Item": "Line 4 — Investment income", "Amount (cents)": _c2d(p1c["4"]), "Whole dollars": p1d["4"]},
        {"Item": "Gross receipts (Item L)", "Amount (cents)": _c2d(p1c["L"]), "Whole dollars": p1d["L"]},
    ])

    ads = usable[has_label(usable, LABEL_JOURNAL_ADS) & ~usable["_expense_type"]]
    ads_c = int(ads["_report_cents"].sum())
    ubi = {"journal_ads_cents": ads_c, "threshold_cents": UBI_GROSS_THRESHOLD * 100,
           "lines": ", ".join(sorted(set(ads["_ez"]) - {""}))}
    if ads_c >= UBI_GROSS_THRESHOLD * 100:
        add_rows(SEV_REVIEW, "Part V line 35a",
                 "Journal ads revenue is $1,000 or more — possible unrelated business income (Form 990-T); CPA to confirm",
                 ads, amount=ads_c)

    elig = [
        {"Test": "Gross receipts (Item L)", "Amount": _c2d(p1c["L"]),
         "Rule": f"Form 990 required if ${GROSS_RECEIPTS_FORM990_LIMIT:,} or more",
         "Result": "FILE FORM 990" if p1d["L"] >= GROSS_RECEIPTS_FORM990_LIMIT else "OK for 990-EZ"},
        {"Test": "Total assets (Part II line 25, column B)", "Amount": _c2d(p2c["25"][1]),
         "Rule": f"Form 990 required if ${TOTAL_ASSETS_FORM990_LIMIT:,} or more",
         "Result": "FILE FORM 990" if p2d["25"][1] >= TOTAL_ASSETS_FORM990_LIMIT else "OK for 990-EZ"},
        {"Test": "Gross receipts ≤ $50,000 (information)", "Amount": _c2d(p1c["L"]),
         "Rule": "Form 990-N may be an option based on the 3-year average — CPA to confirm",
         "Result": "Possible 990-N" if p1d["L"] <= GROSS_RECEIPTS_990N_LIMIT else "Not applicable"},
    ]
    eligibility = pd.DataFrame(elig)
    if p1d["L"] >= GROSS_RECEIPTS_FORM990_LIMIT:
        add(SEV_BLOCKER, "Eligibility", "Gross receipts are $200,000 or more — must file Form 990, not 990-EZ", 0, p1c["L"])
    if p2d["25"][1] >= TOTAL_ASSETS_FORM990_LIMIT:
        add(SEV_BLOCKER, "Eligibility", "Total assets are $500,000 or more — must file Form 990, not 990-EZ", 0, p2c["25"][1])
    if p1d["L"] <= GROSS_RECEIPTS_990N_LIMIT:
        add(SEV_INFO, "Eligibility", "Gross receipts are $50,000 or less — Form 990-N may be an option (3-year average; CPA to confirm)",
            0, p1c["L"])

    # ---------------- 1099-NEC ----------------
    thr_c, thr_note = nec_threshold_cents(tax_year)
    nec_rows = usable[usable["_expense_type"] & (usable["1099-NEC Payee"].str.strip() != "")]
    nec = []
    for payee, g in nec_rows.groupby("1099-NEC Payee"):
        amt = int(g["_report_cents"].sum())
        nec.append({"Payee": payee, "Payments": len(g), "Amount": _c2d(amt), "Months": _months_str(g["_month"]),
                    "Labels": "; ".join(sorted(set(g["_label_any"]))),
                    "At/above threshold": "Yes — file 1099-NEC" if amt >= thr_c else "No",
                    "Over $100,000 (Part VI line 51)": "Yes" if amt > PART_VI_LINE51_THRESHOLD * 100 else ""})
    nec_df = pd.DataFrame(nec, columns=["Payee", "Payments", "Amount", "Months", "Labels", "At/above threshold",
                                        "Over $100,000 (Part VI line 51)"])
    nec_df = nec_df.sort_values("Amount", ascending=False).reset_index(drop=True)
    for _, r in nec_df.iterrows():
        if r["At/above threshold"].startswith("Yes"):
            add(SEV_INFO, "1099-NEC", f"1099-NEC required: {r['Payee']}", r["Payments"], dollars_to_cents(r["Amount"]),
                r["Months"], detail="Confirm W-9 on file.")
        if r["Over $100,000 (Part VI line 51)"]:
            add(SEV_REVIEW, "Part VI line 51", f"Contractor paid over $100,000: {r['Payee']} — list on Part VI line 51",
                r["Payments"], dollars_to_cents(r["Amount"]), r["Months"])
    if tax_year not in NEC_THRESHOLDS_BY_YEAR and tax_year > 2025:
        add(SEV_REVIEW, "1099-NEC", "1099-NEC threshold for this year not in the app", detail=thr_note)
    cos = usable[has_label(usable, LABEL_CHIEF_OF_STAFF)]
    months_present = sorted({int(x) for x in usable["_month"]})
    no_cos = [mth for mth in months_present if not (cos["_month"] == mth).any()]
    if no_cos:
        add(SEV_REVIEW, "1099-NEC", f"No '{LABEL_CHIEF_OF_STAFF}' payment in a month (expected monthly)",
            len(no_cos), 0, _months_str(no_cos))
    add_rows(SEV_REVIEW, "1099-NEC", "Chief of Staff payments with no 1099-NEC Payee",
             cos[cos["1099-NEC Payee"].str.strip() == ""],
             detail="Legacy months have no 1099-NEC Payee column." if cos["_legacy"].any() else "")
    due = nec_due_date(tax_year)
    nec_info = {"threshold": fmt_money(thr_c), "threshold_note": thr_note,
                "due_date": due.strftime("%A, %B %d, %Y").replace(" 0", " "),
                "reminders": (f"Have a Form W-9 on file for every payee. {tax_year} Forms 1099-NEC are due to recipients "
                              f"and the IRS by {due.strftime('%B %d, %Y').replace(' 0', ' ')}"
                              + (" (January 31 falls on a weekend)." if due.day != 31 else "."))}

    # ---------------- Transaction-level checks ----------------
    allrows = df
    add_rows(SEV_BLOCKER, "Data", "Unparseable Amount (row excluded from all totals)", allrows[~allrows["_amount_ok"]], amount=0)
    add_rows(SEV_BLOCKER, "Data", "Unparseable Year/Month (row excluded from all totals)", allrows[~allrows["_ym_ok"]])
    add_rows(SEV_REVIEW, "Data", "Unparseable Date", usable[~usable["_date_ok"]])
    add_rows(SEV_REVIEW, "Data", "Date outside the row's Year/Month", usable[usable["_date_ok"] & ~usable["_date_in_month"]])
    add_rows(SEV_REVIEW, "Tagging", "Needs Further Investigation = True", usable[usable["_nfi"]])
    add_rows(SEV_INFO, "Tagging", "Potential Sponsorship = True (confirm contribution vs. sponsorship treatment)",
             usable[usable["_sponsorship"]])
    nz = usable[usable["_cents"] != 0]
    add_rows(SEV_BLOCKER, "Part I", "Revenue rows with no Form 990 revenue line — missing from Part I",
             nz[(nz["_cents"] > 0) & (nz["_rev990"] == "") & (nz["_exp990"] == "") & (nz["_ez"] == "")])
    add_rows(SEV_BLOCKER, "Part I", "Expense rows with no Form 990 expense line — missing from Part I",
             nz[(nz["_cents"] < 0) & (nz["_rev990"] == "") & (nz["_exp990"] == "") & (nz["_ez"] == "")],
             detail="Not guessed. Re-run the month through Tool 1 or tag the row, then re-upload.")
    unrec = nz[~nz["_ez"].isin(EZ_REVENUE_LINES + EZ_EXPENSE_LINES)
               & ~((nz["_rev990"] == "") & (nz["_exp990"] == "") & (nz["_ez"] == ""))]
    add_rows(SEV_BLOCKER, "Part I", "Form 990 / 990-EZ line code not recognized — missing from Part I", unrec)
    add_rows(SEV_REVIEW, "Tagging", "Form 990 line blank but 990-EZ line present (Tool 1 value used)",
             nz[nz["_ez"].isin(EZ_REVENUE_LINES + EZ_EXPENSE_LINES) & (nz["_rev990"] == "") & (nz["_exp990"] == "")])
    add_rows(SEV_REVIEW, "Tagging", "990-EZ line blank in a current-format file — derived from the Form 990 line",
             usable[usable["_ez_derived_current"]])
    add_rows(SEV_REVIEW, "Tagging", "Tool 1's 990-EZ line differs from the Form 990 → 990-EZ mapping (Tool 1 value used)",
             usable[usable["_ez_mismatch"]])
    mism = nz[((nz["_cents"] > 0) & ((nz["_exp990"] != "") | nz["_on_exp_line"]))
              | ((nz["_cents"] < 0) & ((nz["_rev990"] != "") | nz["_on_rev_line"]))
              | ((nz["_rev990"] != "") & (nz["_exp990"] != ""))]
    add_rows(SEV_REVIEW, "Tagging", "Revenue row carrying an expense line or vice versa (netted against its line)", mism,
             detail="Usually a refund or chargeback; confirm the line.")
    exp_rows = usable[usable["_expense_type"] & (usable["_cents"] != 0)]
    add_rows(SEV_REVIEW, "Functional", "Expenses with blank Form 990 Functional Category",
             exp_rows[exp_rows["Form 990 Functional Category"] == ""])
    add_rows(SEV_REVIEW, "Functional", "Expenses with an unrecognized functional category",
             exp_rows[(exp_rows["Form 990 Functional Category"] != "")
                      & ~exp_rows["Form 990 Functional Category"].isin(VALID_FUNCTIONAL_CATEGORIES)])
    add_rows(SEV_BLOCKER, "Part I", "990-EZ line 11 used (only for 501(c)(8)/(9)/(17) member benefits — not FAOA)",
             usable[usable["_ez"] == "11"])
    if p1c["6d"] < 0:
        add(SEV_INFO, "Part I", "Line 6d is a net loss (allowed; shown in parentheses on the form)", 0, p1c["6d"])
    if p1c["5a"] and not inputs.line_5b:
        add(SEV_REVIEW, "Part I", "Line 5a has sales of assets but line 5b (cost basis) is 0", 0, p1c["5a"])
    if p1c["7a"] and not inputs.line_7b:
        add(SEV_REVIEW, "Part I", "Line 7a has inventory sales but line 7b (cost of goods sold) is 0", 0, p1c["7a"])

    # Legacy
    leg = usable[usable["_legacy"]]
    if not leg.empty:
        add(SEV_INFO, "Legacy", "Legacy months (old Tool 1 format; old category columns dropped, 990-EZ line derived)",
            len(leg), 0, _months_str(leg["_month"]),
            detail="Re-run these months through the new Tool 1 for best results.")
        lg = leg[leg["_ez"] == "10"]
        lc = leg[leg["_ez"] == "13"]
        add(SEV_REVIEW, "Legacy",
            "Legacy months cannot support Grant Recipient or 1099-NEC Payee (Schedule O line 10 and 1099 totals incomplete)",
            len(lg) + len(lc), int(lg["_report_cents"].sum() + lc["_report_cents"].sum()), _months_str(leg["_month"]),
            detail=f"{len(lg)} grant row(s) and {len(lc)} line-13 contractor row(s) in legacy months.")
        add_rows(SEV_INFO, "Legacy", "Legacy grants: blank expense line set to Form 990 line 2 (→ 990-EZ line 10)",
                 leg[leg["_legacy_grant_fix"]],
                 detail="Line 2 = grants to individuals; if a recipient was an organization it is Form 990 line 1 (990-EZ line is 10 either way).")
        add_rows(SEV_INFO, "Legacy", "Legacy Program expenses: Program Service (Part III) inferred from labels",
                 leg[leg["_ps_inferred"]])

    # Part II / reconciliation
    if not any(any(v) for v in p2_in.values()):
        add(SEV_BLOCKER, "Part II", "Part II balances not entered (line 22 bank balances at beginning and end of year)")
    diff_d = p2d["27"][1] - p1d["21"]
    if diff_d != 0:
        add(SEV_BLOCKER, "Part II", "Part II line 27 column (B) does not equal Part I line 21", 0,
            p2c["27"][1] - p1c["21"],
            detail=(f"Line 27(B) {fmt_whole(p2d['27'][1])} vs line 21 {fmt_whole(p1d['21'])} "
                    f"(difference {fmt_whole(diff_d)}; in cents {fmt_money(p2c['27'][1] - p1c['21'])}). On a cash basis "
                    "this usually means a missing month, an uncategorized transaction, or an activity that belongs on line 20."))
    if inputs.line_19_override is not None and p1d["19"] != p2d["27"][0]:
        add(SEV_REVIEW, "Part II", "Line 19 was overridden and differs from Part II line 27 column (A)", 0,
            p1c["19"] - p2c["27"][0])
    if inputs.prior_year_line_21 is not None and round_to_dollar(inputs.prior_year_line_21) != p1d["19"]:
        add(SEV_BLOCKER, "Part I", "Line 19 does not agree with last year's line 21", 0,
            p1c["19"] - inputs.prior_year_line_21,
            detail=f"Line 19 {fmt_whole(p1d['19'])} vs prior-year line 21 {fmt_whole(round_to_dollar(inputs.prior_year_line_21))}.")

    # Part III
    add_rows(SEV_REVIEW, "Part III", "Program expenses with blank Program Service (Part III) — included in line 31",
             usable[usable["_program"] & (usable["Program Service (Part III)"].str.strip() == "")])
    add_rows(SEV_REVIEW, "Part III", "Program-category expense on line 6c (direct event expense) — confirm functional category",
             usable[usable["_program"] & (usable["_ez"] == "6c")])
    if not inputs.primary_purpose.strip():
        add(SEV_REVIEW, "Part III", "Primary exempt purpose not entered")
    for _, r in part3[part3["Line"].isin(PART_III_TOP_LINES + ["31"])].iterrows():
        if r["Expenses (cents)"] and not str(r["Description"]).strip():
            add(SEV_REVIEW, "Part III", f"Line {r['Line']} description not entered ({r['Program service'] or 'other'})",
                0, r["Expenses (cents)"])

    add(SEV_INFO, "Form", f"Line wording is from the {FORM_REVISION_USED}; compare with the {tax_year} form when released")

    over100k = nec_df[nec_df["Over $100,000 (Part VI line 51)"] == "Yes"]
    entry_other = pd.DataFrame([
        {"Line": "IV", "Form text": OTHER_ITEM_LABELS["IV"],
         "Suggested entry": "List each officer and director. Do not list the Chief of Staff (board determination: "
                            "not an officer or key employee)."},
        {"Line": "35a", "Form text": OTHER_ITEM_LABELS["35a"],
         "Suggested entry": (f"Yes, if the CPA confirms Journal ads ({fmt_money(ads_c)}) are unrelated business income; "
                             "then answer 35b (Form 990-T filed?)" if ads_c >= UBI_GROSS_THRESHOLD * 100
                             else f"No — Journal ads {fmt_money(ads_c)} (under $1,000)")},
        {"Line": "50", "Form text": OTHER_ITEM_LABELS["50"],
         "Suggested entry": "None" if p1c["12"] == 0 else "Review — line 12 has salaries; list any employee over $100,000"},
        {"Line": "51", "Form text": OTHER_ITEM_LABELS["51"],
         "Suggested entry": "None" if over100k.empty else "List: " + "; ".join(
             f"{r['Payee']} ({fmt_money(dollars_to_cents(r['Amount']))})" for _, r in over100k.iterrows())},
        {"Line": "52", "Form text": OTHER_ITEM_LABELS["52"], "Suggested entry": "Yes — attach Schedule A"},
    ])

    checks.sort(key=lambda c: (SEVERITY_ORDER.get(c.severity, 9), c.area, c.title))

    trans = df.copy()
    return AnnualReport(
        tax_year=tax_year, title=REPORT_TITLE_TEMPLATE.format(year=tax_year),
        part1_cents=p1c, part1_dollars=p1d, paren_6b_cents=paren_cents, paren_6b_dollars=paren_d,
        part2_cents=p2c, part2_dollars=p2d, part3_lines=part3, part3_programs=progs,
        primary_purpose=inputs.primary_purpose,
        entry_heading=entry_heading, entry_part1=entry_part1, entry_part2=entry_part2, entry_part3=entry_part3,
        entry_other=entry_other,
        part1_detail=part1_detail, monthly_trend=monthly_trend, functional_totals=functional_totals,
        functional_by_line=functional_by_line, form990_line_detail=form990_line_detail,
        ticket_split_table=ticket_split_table, sched_o_line8=sched_o_line8, sched_o_line10=sched_o_line10,
        sched_o_grantees_over=sched_o_grantees_over, sched_o_line16=sched_o_line16, sched_o_text=sched_o_text,
        sched_b=sched_b, sched_b_thresholds=sched_b_thresholds, sched_g=sched_g, sched_a=sched_a, ubi=ubi,
        nec=nec_df, nec_info=nec_info, eligibility=eligibility, coverage=month_coverage(df),
        checks=checks, transactions=trans,
    )


def ingest_checks(files: List[LoadedFile], df: pd.DataFrame, tax_year: Optional[int],
                  dup_choices: Dict[Tuple[int, int], str]) -> List[Check]:
    """File-level checks: unreadable files, missing columns, duplicates, years, missing months. Pure."""
    out: List[Check] = []
    for f in files:
        if f.error:
            out.append(Check(SEV_BLOCKER, "Upload", f"File not used: {f.name}", detail=f.error))
        if f.missing_columns:
            out.append(Check(SEV_REVIEW, "Upload", f"{f.name}: missing column(s) added as blanks",
                             detail=", ".join(f.missing_columns)))
        if f.encoding_note:
            out.append(Check(SEV_REVIEW, "Upload", f"{f.name}: encoding", detail=f.encoding_note))
    for ym, names in find_duplicate_months(files).items():
        kept = dup_choices.get(ym)
        if kept in names:
            out.append(Check(SEV_INFO, "Upload", f"Duplicate month {ym[0]}-{ym[1]:02d}: kept {kept}",
                             len(names), 0, MONTH_ABBR.get(ym[1], ""),
                             detail="Dropped: " + ", ".join(n for n in names if n != kept)))
        else:
            out.append(Check(SEV_BLOCKER, "Upload", f"Duplicate month {ym[0]}-{ym[1]:02d} not resolved",
                             len(names), 0, MONTH_ABBR.get(ym[1], ""), detail=", ".join(names)))
    years = detect_tax_years(df) if len(df) else []
    if len(years) > 1:
        out.append(Check(SEV_BLOCKER, "Upload", "More than one tax year in the uploaded files",
                         detail=", ".join(map(str, years))))
    if tax_year is not None and len(df):
        present = {int(m) for m, y, ok in zip(df["_month"], df["_year"], df["_ym_ok"]) if ok and y == tax_year}
        missing = [mth for mth in range(1, 13) if mth not in present]
        if missing:
            out.append(Check(SEV_BLOCKER, "Upload", "Missing months — the year is incomplete", len(missing), 0,
                             _months_str(missing)))
    return out


# =============================================================================
# EXPORTS — text report, Excel workbook, CSV
# =============================================================================

def transactions_export(df: pd.DataFrame) -> pd.DataFrame:
    out = df[EXPORT_COLUMNS].copy()
    out["Amount"] = [(c / 100 if ok else raw) for c, ok, raw in zip(df["_cents"], df["_amount_ok"], df["Amount"])]
    return out


def _text_table(df: pd.DataFrame, money_cols=(), whole_cols=(), max_width=60) -> List[str]:
    if df is None or df.empty:
        return ["  (none)"]
    shown = df.copy()
    for c in shown.columns:
        if c in money_cols:
            shown[c] = shown[c].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else fmt_money(dollars_to_cents(v)))
        elif c in whole_cols:
            shown[c] = shown[c].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else fmt_whole(v))
        else:
            shown[c] = shown[c].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))
        shown[c] = shown[c].map(lambda s: s if len(s) <= max_width else s[: max_width - 1] + "…")
    widths = {c: max(len(str(c)), *(len(v) for v in shown[c])) for c in shown.columns}
    right = set(money_cols) | set(whole_cols)

    def fmt_row(vals):
        return "  " + " | ".join((v.rjust(widths[c]) if c in right else v.ljust(widths[c]))
                                 for c, v in zip(shown.columns, vals))
    lines = [fmt_row([str(c) for c in shown.columns]), "  " + "-+-".join("-" * widths[c] for c in shown.columns)]
    lines += [fmt_row(list(r)) for r in shown.itertuples(index=False)]
    return lines


def build_text_report(rep: AnnualReport) -> str:
    L: List[str] = []
    bar = "=" * 96

    def section(t):
        L.extend(["", bar, t, bar])

    L += [rep.title, ORG_NAME, f"Generated {dt.date.today().isoformat()} — cash basis, calendar year {rep.tax_year}",
          f"Line wording: {FORM_REVISION_USED}. Whole dollars; totals computed from rounded entries."]
    nb = sum(c.severity == SEV_BLOCKER for c in rep.checks)
    nr = sum(c.severity == SEV_REVIEW for c in rep.checks)
    L.append(f"Filing checks: {nb} blocker(s), {nr} item(s) to review — see FILING CHECKS.")

    section("FORM 990-EZ ENTRY SHEET — HEADING ITEMS")
    L += _text_table(rep.entry_heading, max_width=110)
    section("FORM 990-EZ ENTRY SHEET — PART I (whole dollars)")
    L += _text_table(rep.entry_part1[["Line", "Description", "Amount ($)"]], whole_cols=["Amount ($)"], max_width=100)
    section("FORM 990-EZ ENTRY SHEET — PART II BALANCE SHEET (whole dollars)")
    L += _text_table(rep.entry_part2, whole_cols=["(A) Beginning of year ($)", "(B) End of year ($)"], max_width=80)
    section("FORM 990-EZ ENTRY SHEET — PART III PROGRAM SERVICE ACCOMPLISHMENTS (whole dollars)")
    L.append(f"  {PART_III_PURPOSE_LABEL}")
    L.append(f"    {rep.primary_purpose or '(not entered)'}")
    for _, r in rep.part3_lines.iterrows():
        L.append(f"  Line {r['Line']}: {r['Program service'] or '(none)'}")
        if r["Line"] != "32":
            L.append(f"    Description: {r['Description'] or '(not entered)'}")
            L.append(f"    Grants: {fmt_whole(r['Grants ($)'])}   Foreign grants: {r['Foreign grants']}   "
                     f"Expenses ({r['Line']}a): {fmt_whole(r['Expenses ($)'])}")
        else:
            L.append(f"    Total program service expenses: {fmt_whole(r['Expenses ($)'])}")

    section("FORM 990-EZ ENTRY SHEET — PARTS IV–VI (items the bank data can answer)")
    L += _text_table(rep.entry_other, max_width=110)

    section("PART I DETAIL (cents)")
    L += _text_table(rep.part1_detail[["Line", "Detail", "Rows", "Amount (cents)", "Whole-dollar entry"]],
                     money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"], max_width=70)
    section("FUNDRAISING EVENTS — TICKET SPLIT (line 6b → line 1)")
    L += _text_table(rep.ticket_split_table, money_cols=["Line 6b gross", "Contribution portion moved to line 1",
                                                         "Remaining on line 6b"], max_width=60)
    section("MONTHLY TREND (990-EZ line × month)")
    L += _text_table(rep.monthly_trend.drop(columns=["Description"]),
                     money_cols=[MONTH_ABBR[i] for i in range(1, 13)] + ["Annual total"])
    section("FUNCTIONAL EXPENSES")
    L += _text_table(rep.functional_totals, money_cols=["Amount"])

    section("SCHEDULE O SUPPORT")
    L.append("Line 8 — Other revenue")
    L += _text_table(rep.sched_o_line8, money_cols=["Amount"])
    L.append("")
    L.append("Line 10 — Grants and similar amounts paid (by recipient)")
    L += _text_table(rep.sched_o_line10[["Grant Recipient", "Class of activity", "Amount", "Payments", "Months"]],
                     money_cols=["Amount"])
    L.append("")
    L.append(f"Grantees over ${GRANT_LISTING_THRESHOLD:,} for the year (list in Schedule O)")
    L += _text_table(rep.sched_o_grantees_over, money_cols=["Amount"])
    L.append("")
    L.append("Line 16 — Other expenses")
    L += _text_table(rep.sched_o_line16, money_cols=["Amount"])
    L.append("")
    for k, v in rep.sched_o_text.items():
        L.append(f"{k}: {v or '(none entered)'}")

    section("SCHEDULE B SUPPORT — CONTRIBUTORS (line 1)")
    t = rep.sched_b_thresholds
    L.append(f"  General rule threshold: {fmt_money(t['general_cents'])}. Special rule (33⅓% support test): greater of "
             f"$5,000 or 2% of line 1 ({fmt_money(t['line1_cents'])}) = {fmt_money(t['special_cents'])}.")
    L += _text_table(rep.sched_b, money_cols=["Amount"])
    section("SCHEDULE G TEST")
    L += _text_table(rep.sched_g, money_cols=["Amount"], max_width=80)
    section("SCHEDULE A SUPPORT (this year; public support test)")
    L += _text_table(rep.sched_a, money_cols=["Amount (cents)"], whole_cols=["Whole dollars"])
    section("PART V LINE 35a — UNRELATED BUSINESS INCOME / ELIGIBILITY")
    L.append(f"  Journal ads revenue: {fmt_money(rep.ubi['journal_ads_cents'])} "
             f"({'$1,000 or more — Form 990-T question; CPA to confirm' if rep.ubi['journal_ads_cents'] >= rep.ubi['threshold_cents'] else 'under $1,000'})")
    L += _text_table(rep.eligibility, money_cols=["Amount"], max_width=80)

    section("1099-NEC SUMMARY")
    L.append(f"  Threshold: {rep.nec_info['threshold']} — {rep.nec_info['threshold_note']}")
    L.append(f"  {rep.nec_info['reminders']}")
    L += _text_table(rep.nec, money_cols=["Amount"])

    section("FILING CHECKS")
    cdf = checks_frame(rep.checks)
    L += _text_table(cdf, money_cols=["Amount"], max_width=90)
    L += ["", bar, f"End of {rep.title}", bar]
    return "\n".join(L)


def checks_frame(checks: List[Check]) -> pd.DataFrame:
    return pd.DataFrame([{"Severity": c.severity, "Area": c.area, "Check": c.title, "Count": c.count,
                          "Amount": _c2d(c.amount_cents), "Months": c.months, "Detail": c.detail} for c in checks],
                        columns=["Severity", "Area", "Check", "Count", "Amount", "Months", "Detail"])


def check_detail_frame(rep: AnnualReport) -> pd.DataFrame:
    rows = []
    t = rep.transactions
    for c in rep.checks:
        for i in c.row_ids:
            if i in t.index:
                r = t.loc[i]
                rows.append({"Severity": c.severity, "Check": c.title, "Source File": r["Source File"],
                             "Date": r["Date"], "Description": r["Description"],
                             "Amount": r["_cents"] / 100 if r["_amount_ok"] else r["Amount"],
                             "Itemization Label (990)": r["Itemization Label (990)"],
                             "Form 990-EZ Line": r["Form 990-EZ Line"]})
    return pd.DataFrame(rows, columns=["Severity", "Check", "Source File", "Date", "Description", "Amount",
                                       "Itemization Label (990)", "Form 990-EZ Line"])


MONEY_FMT = '"$"#,##0.00;[Red]-"$"#,##0.00'
WHOLE_FMT = '"$"#,##0;[Red]-"$"#,##0'
HEADER_FILL = PatternFill("solid", fgColor="1F3864") if PatternFill else None
TITLE_FONT = Font(bold=True, size=13) if Font else None
HEADER_FONT = Font(bold=True, color="FFFFFF") if Font else None


def _write_table(ws, df: pd.DataFrame, start_row: int, title: Optional[str] = None,
                 money_cols=(), whole_cols=(), widths: Dict[int, int] = None) -> int:
    r = start_row
    if title:
        ws.cell(row=r, column=1, value=title).font = TITLE_FONT
        r += 1
    for j, c in enumerate(df.columns, start=1):
        cell = ws.cell(row=r, column=j, value=str(c))
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    header_row = r
    for rec in df.itertuples(index=False):
        r += 1
        for j, (c, v) in enumerate(zip(df.columns, rec), start=1):
            if v is not None and isinstance(v, float) and pd.isna(v):
                v = None
            cell = ws.cell(row=r, column=j, value=v)
            if c in money_cols and isinstance(v, (int, float)):
                cell.number_format = MONEY_FMT
            elif c in whole_cols and isinstance(v, (int, float)):
                cell.number_format = WHOLE_FMT
            if isinstance(v, str) and len(v) > 60:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    if widths is not None:
        for j, c in enumerate(df.columns, start=1):
            vals = [len(str(c))] + [len(f"{v:,.2f}") if isinstance(v, float) else len(str(v)) for v in df[c]]
            widths[j] = min(max(widths.get(j, 8), max(vals) + 2), 70)
    return r + 2 if df is not None else header_row + 2


def _apply_widths(ws, widths: Dict[int, int]):
    for j, w in widths.items():
        ws.column_dimensions[get_column_letter(j)].width = w


def build_excel(rep: AnnualReport) -> bytes:
    if OPENPYXL_ERROR:
        raise RuntimeError(OPENPYXL_ERROR)
    wb = Workbook()
    money = lambda df: [c for c in df.columns if c in ("Amount", "Deposits", "Withdrawals", "Net", "Line 6b gross",
                                                       "Contribution portion moved to line 1", "Remaining on line 6b",
                                                       "Amount (cents)", "Annual total") or c in MONTH_ABBR.values()
                        or c in VALID_FUNCTIONAL_CATEGORIES or c in ("Total", "(blank)")]

    # 990-EZ Entry
    ws = wb.active
    ws.title = "990-EZ Entry"
    w: Dict[int, int] = {}
    ws.cell(row=1, column=1, value=rep.title).font = Font(bold=True, size=14)
    ws.cell(row=2, column=1, value=f"{ORG_NAME} — whole dollars; totals computed from rounded entries. "
                                   f"Line wording: {FORM_REVISION_USED}.")
    r = _write_table(ws, rep.entry_heading, 4, "Heading items (above Part I)", widths=w)
    r = _write_table(ws, rep.entry_part1, r, PART_I_TITLE, whole_cols=["Amount ($)"], widths=w)
    r = _write_table(ws, rep.entry_part2, r, "Part II — Balance Sheets",
                     whole_cols=["(A) Beginning of year ($)", "(B) End of year ($)"], widths=w)
    r = _write_table(ws, rep.entry_part3, r, "Part III — Statement of Program Service Accomplishments",
                     whole_cols=["Grants ($)", "Expenses ($)"], widths=w)
    r = _write_table(ws, rep.entry_other, r, "Parts IV–VI — items the bank data can answer", widths=w)
    _apply_widths(ws, w)
    ws.column_dimensions["B"].width = 90
    ws.freeze_panes = "A3"  # report title and note stay visible

    def simple(name, df, money_cols=None, whole_cols=(), title=None):
        s = wb.create_sheet(name)
        ww: Dict[int, int] = {}
        _write_table(s, df, 1, title, money_cols=money(df) if money_cols is None else money_cols,
                     whole_cols=whole_cols, widths=ww)
        _apply_widths(s, ww)
        s.freeze_panes = "A3" if title else "A2"
        return s

    simple("Part I Detail", rep.part1_detail, money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"])
    simple("Monthly Trend", rep.monthly_trend)

    s = wb.create_sheet("Part III")
    ww = {}
    p3 = rep.part3_lines.copy()
    p3["Grants"] = p3["Grants (cents)"].map(_c2d)
    p3["Expenses"] = p3["Expenses (cents)"].map(_c2d)
    p3 = p3[["Line", "Program service", "Description", "Grants", "Grants ($)", "Foreign grants", "Expenses", "Expenses ($)"]]
    s.cell(row=1, column=1, value=PART_III_PURPOSE_LABEL).font = TITLE_FONT
    s.cell(row=2, column=1, value=rep.primary_purpose or "(not entered)")
    r = _write_table(s, p3, 4, "Lines 28–32", money_cols=["Grants", "Expenses"],
                     whole_cols=["Grants ($)", "Expenses ($)"], widths=ww)
    progs = rep.part3_programs.copy()
    if not progs.empty:
        progs["Expenses"] = progs["Expenses (cents)"].map(_c2d)
        progs["Grants"] = progs["Grants (cents)"].map(_c2d)
        progs = progs[["Program service", "Rows", "Expenses", "Grants"]]
    _write_table(s, progs, r, "All program services (sorted by expense)", money_cols=["Expenses", "Grants"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A5"

    s = wb.create_sheet("Schedule O")
    ww = {}
    r = _write_table(s, rep.sched_o_line8, 1, "Line 8 — Other revenue", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_line10.drop(columns=["Labels"]), r, "Line 10 — Grants by recipient",
                     money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_grantees_over, r, f"Grantees over ${GRANT_LISTING_THRESHOLD:,} (list in Schedule O)",
                     money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_line16, r, "Line 16 — Other expenses", money_cols=["Amount"], widths=ww)
    txt = pd.DataFrame([{"Item": k, "Explanation": v} for k, v in rep.sched_o_text.items()])
    _write_table(s, txt, r, "Narrative explanations", widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A2"

    s = wb.create_sheet("Schedule B")
    ww = {}
    t = rep.sched_b_thresholds
    s.cell(row=1, column=1, value=(f"General rule: {fmt_money(t['general_cents'])}. Special rule (33⅓% test): greater of "
                                   f"$5,000 or 2% of line 1 = {fmt_money(t['special_cents'])}.")).font = Font(bold=True)
    _write_table(s, rep.sched_b, 3, None, money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A4"

    s = wb.create_sheet("1099-NEC")
    ww = {}
    s.cell(row=1, column=1, value=f"Threshold {rep.nec_info['threshold']}. {rep.nec_info['reminders']}").font = Font(bold=True)
    _write_table(s, rep.nec, 3, None, money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A4"

    s = wb.create_sheet("Other Schedules")
    ww = {}
    r = _write_table(s, rep.sched_g, 1, "Schedule G test", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_a, r, "Schedule A support (this year)", money_cols=["Amount (cents)"],
                     whole_cols=["Whole dollars"], widths=ww)
    ubi = pd.DataFrame([{"Item": "Journal ads revenue (Part V line 35a test, $1,000 or more)",
                         "Amount": _c2d(rep.ubi["journal_ads_cents"]),
                         "Result": "Review — Form 990-T question" if rep.ubi["journal_ads_cents"] >= rep.ubi["threshold_cents"] else "Under $1,000"}])
    r = _write_table(s, ubi, r, "Unrelated business income", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.eligibility, r, "Form 990-EZ eligibility", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.ticket_split_table, r, "Fundraising-event ticket split", widths=ww,
                     money_cols=["Line 6b gross", "Contribution portion moved to line 1", "Remaining on line 6b"])
    r = _write_table(s, rep.functional_totals, r, "Functional expense totals", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.functional_by_line, r, "Functional expenses by 990-EZ line", widths=ww,
                     money_cols=[c for c in rep.functional_by_line.columns if c != "990-EZ line"])
    _write_table(s, rep.form990_line_detail, r, "Form 990 line detail", money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A2"

    simple("Checks", checks_frame(rep.checks), money_cols=["Amount"])
    simple("Check Detail", check_detail_frame(rep), money_cols=["Amount"])
    simple("Coverage", rep.coverage, money_cols=["Deposits", "Withdrawals", "Net"])
    simple("All Transactions", transactions_export(rep.transactions), money_cols=["Amount"])

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def build_csv(rep: AnnualReport) -> bytes:
    return transactions_export(rep.transactions).to_csv(index=False).encode("utf-8-sig")


# =============================================================================
# STREAMLIT UI
# =============================================================================

def display_frame(df: pd.DataFrame, money_cols=(), whole_cols=()) -> pd.DataFrame:
    out = df.copy()
    for c in out.columns:
        if c in money_cols:
            out[c] = out[c].map(lambda v: "" if v is None or pd.isna(v) else fmt_money(dollars_to_cents(v)))
        elif c in whole_cols:
            out[c] = out[c].map(lambda v: "" if v is None or pd.isna(v) else fmt_whole(v))
    return out


def check_password():
    """Simple password gate using Streamlit secrets (APP_PASSWORD)."""
    secret_key = "APP_PASSWORD"
    if secret_key not in st.secrets:
        st.error(f"Missing `{secret_key}` in Streamlit secrets. Set it in the app settings on Streamlit Cloud.")
        st.stop()
    if st.session_state.get("password_correct"):
        return
    st.title(APP_NAME)
    st.write("This tool is password protected.")
    password = st.text_input("Enter password", type="password")
    if password == "":
        st.stop()
    if hmac.compare_digest(str(password), str(st.secrets[secret_key])):
        st.session_state["password_correct"] = True
        (getattr(st, "rerun", None) or st.experimental_rerun)()
    else:
        st.error("Incorrect password.")
        st.stop()


def _money_input(label, key, help=None, value=0.0):
    return dollars_to_cents(st.number_input(label, value=float(value), step=1.0, format="%.2f", key=key, help=help))


def main():
    st.set_page_config(page_title=APP_NAME, layout="wide")
    check_password()
    if OPENPYXL_ERROR:
        st.warning(OPENPYXL_ERROR + " Everything except the Excel download works in the meantime.")

    st.title(APP_NAME)
    st.write(
        "Upload the monthly CSVs from **Tool 1** (up to 12). The app produces the **numbers to type into "
        "Form 990-EZ** (whole dollars), the supporting schedules, a 1099-NEC summary and a consolidated list of "
        "filing checks. Nothing is stored — all processing happens in memory."
    )

    # ---------------- Step 1: upload ----------------
    st.header("Step 1 — Upload monthly CSVs")
    uploads = st.file_uploader("Tool 1 exports: FAOA_Monthly_Financial_Activity_Report_YYYY_MM.csv",
                               type=["csv"], accept_multiple_files=True)
    if not uploads:
        st.info("Upload at least one monthly CSV to continue.")
        st.stop()
    files = [read_monthly_csv(f.getvalue(), f.name) for f in uploads]
    for f in files:
        if f.error:
            st.error(f"**{f.name}** was not used: {f.error}")

    dups = find_duplicate_months(files)
    keep: Dict[Tuple[int, int], str] = {}
    if dups:
        st.warning("The same month was uploaded more than once. Choose which file to keep for each month.")
        choose = "— choose a file —"
        for ym, names in sorted(dups.items()):
            pick = st.selectbox(f"{MONTH_ABBR.get(ym[1], ym[1])} {ym[0]} — keep which file?", [choose] + names,
                                key=f"dup_{ym[0]}_{ym[1]}")
            if pick != choose:
                keep[ym] = pick
    combined, unresolved = combine_files(files, keep)
    if unresolved:
        st.error("Resolve the duplicate months above to continue.")
        st.stop()
    if combined.empty:
        st.error("No usable rows in the uploaded files.")
        st.stop()

    df = prepare_transactions(combined)
    years = detect_tax_years(df)
    if len(years) != 1:
        st.error(f"The files must all be for one tax year. Found: {', '.join(map(str, years)) or 'none'}.")
        st.stop()
    tax_year = years[0]
    pre = ingest_checks(files, df, tax_year, keep)
    st.success(f"Loaded {len(files)} file(s), {len(df)} transactions, tax year {tax_year}.")
    if tax_year != DEFAULT_TAX_YEAR:
        st.info(f"Note: this app was set up for tax year {DEFAULT_TAX_YEAR}; the data is for {tax_year}.")

    cov = month_coverage(df)
    st.subheader("Month-by-month coverage")
    st.dataframe(display_frame(cov, money_cols=["Deposits", "Withdrawals", "Net"]), hide_index=True)
    legacy_months = cov.loc[cov["Legacy"] == "Yes", "Month"].tolist()
    if legacy_months:
        st.warning(
            f"**Legacy months (old Tool 1 format):** {', '.join(legacy_months)}. The old category columns were dropped and the "
            "990-EZ line was derived from the Form 990 line. These months have no Grant Recipient or 1099-NEC Payee data. "
            "**For best results, re-run these months through the new Tool 1 and upload them again.**")

    # ---------------- Step 2: manual inputs ----------------
    st.header("Step 2 — Inputs that aren't in the bank data")
    inputs = ReportInputs()

    with st.expander("Fundraising events — contribution portion of tickets/registrations (line 6b → line 1)", expanded=True):
        events = event_income_by_label(df[df["_amount_ok"] & df["_ym_ok"]])
        if events.empty:
            st.write("No line 6b fundraising-event income in the data.")
        else:
            st.caption("For each event, enter the part of what attendees paid that exceeded the value they received "
                       "(e.g., ticket price minus the per-ticket value Tool 1 noted in Event Purpose). That amount moves "
                       "from line 6b to line 1 and is added to the 6b parenthetical. Leave 0 if none.")
            for _, r in events.iterrows():
                c1, c2 = st.columns([3, 2])
                with c1:
                    st.markdown(f"**{r['Label']}** — {r['Rows']} deposit(s), line 6b gross "
                                f"{fmt_money(r['Line 6b gross (cents)'])}")
                    st.caption(f"Event Purpose notes: {r['Event Purpose notes'] or '(none)'}")
                with c2:
                    inputs.ticket_splits[r["Label"]] = _money_input("Contribution portion ($)", f"split_{r['Label']}")

    with st.expander("Lines 5b and 7b (not in bank data)"):
        inputs.line_5b = _money_input("Line 5b — cost or other basis and sales expenses of assets sold", "l5b")
        inputs.line_7b = _money_input("Line 7b — cost of goods sold", "l7b")

    with st.expander("Part II — Balance sheet (beginning and end of year)", expanded=True):
        st.caption("Line 22: enter each bank/investment account's balance; they are summed.")
        acct_default = pd.DataFrame([{"Account": "Checking", "Beginning of year": 0.0, "End of year": 0.0},
                                     {"Account": "Savings", "Beginning of year": 0.0, "End of year": 0.0}])
        accts = st.data_editor(acct_default, num_rows="dynamic", key="accounts", hide_index=True)
        inputs.bank_accounts = [{"Account": a.get("Account", ""), "boy": dollars_to_cents(a.get("Beginning of year") or 0),
                                 "eoy": dollars_to_cents(a.get("End of year") or 0)}
                                for a in accts.to_dict("records")]
        st.write(f"Line 22 total — (A) {fmt_money(sum(a['boy'] for a in inputs.bank_accounts))}, "
                 f"(B) {fmt_money(sum(a['eoy'] for a in inputs.bank_accounts))}")
        c1, c2 = st.columns(2)
        with c1:
            l23a = _money_input("Line 23 land & buildings — (A) beginning", "l23a")
            l24a = _money_input("Line 24 other assets — (A) beginning", "l24a")
            l26a = _money_input("Line 26 total liabilities — (A) beginning", "l26a")
        with c2:
            l23b = _money_input("Line 23 land & buildings — (B) end", "l23b")
            l24b = _money_input("Line 24 other assets — (B) end", "l24b")
            l26b = _money_input("Line 26 total liabilities — (B) end", "l26b")
        inputs.line_23, inputs.line_24, inputs.line_26 = (l23a, l23b), (l24a, l24b), (l26a, l26b)
        if l24a or l24b:
            inputs.line_24_description = st.text_input("Describe other assets (Schedule O)", key="l24d")
        if l26a or l26b:
            inputs.line_26_description = st.text_input("Describe liabilities (Schedule O)", key="l26d")

    with st.expander("Lines 19 and 20 — net assets", expanded=True):
        use27 = st.checkbox("Line 19 = Part II line 27, column (A) (recommended)", value=True, key="l19use")
        if not use27:
            inputs.line_19_override = _money_input("Line 19 — net assets at beginning of year", "l19")
        if st.checkbox("I have last year's Form 990-EZ line 21 (check that line 19 agrees)", key="py21chk"):
            inputs.prior_year_line_21 = _money_input("Last year's line 21", "py21")
        inputs.line_20 = _money_input("Line 20 — other changes in net assets", "l20",
                                      help="Usually 0 on a cash basis. Requires an explanation in Schedule O.")
        if inputs.line_20:
            inputs.line_20_explanation = st.text_area("Schedule O explanation for line 20", key="l20x")

    progs = program_summary(df[df["_amount_ok"] & df["_ym_ok"]])
    with st.expander("Part III — Program service accomplishments", expanded=True):
        inputs.primary_purpose = st.text_area(PART_III_PURPOSE_LABEL, key="purpose")
        named = [p for p in progs["Program service"].tolist() if p != BLANK_PROGRAM_SERVICE] if not progs.empty else []
        st.caption("Top three programs by expense go on lines 28–30; the rest are combined on line 31. "
                   "Describe services provided and number of persons benefited.")
        for i, name in enumerate(named[:3]):
            row = progs[progs["Program service"] == name].iloc[0]
            st.markdown(f"**Line {PART_III_TOP_LINES[i]}: {name}** — expenses {fmt_money(row['Expenses (cents)'])}, "
                        f"grants {fmt_money(row['Grants (cents)'])}")
            inputs.program_descriptions[name] = st.text_area(f"Description — {name}", key=f"pdesc_{name}")
            inputs.program_foreign[name] = st.checkbox("Includes foreign grants", key=f"pforeign_{name}")
        others = [p for p in progs["Program service"].tolist() if p not in named[:3]] if not progs.empty else []
        if others:
            st.markdown(f"**Line 31 (other program services):** {', '.join(others)}")
            inputs.program_descriptions["__other__"] = st.text_area("Description — other program services (Schedule O)",
                                                                    key="pdesc_other")
            for name in others:
                inputs.program_foreign[name] = st.checkbox(f"{name} includes foreign grants", key=f"pforeign_{name}")

    grants = grant_summary(df[df["_amount_ok"] & df["_ym_ok"]])
    over = grants[(grants["Amount (cents)"] > GRANT_LISTING_THRESHOLD * 100) & (grants["Grant Recipient"] != "(no recipient)")]
    if not over.empty:
        with st.expander(f"Schedule O — grantees over ${GRANT_LISTING_THRESHOLD:,} (details)", expanded=True):
            st.caption("For organizations give the address; for individuals give any relationship to a FAOA insider "
                       "(defaults to the note Tool 1 recorded after the name).")
            base = pd.DataFrame([{"Grant Recipient": r["Grant Recipient"], "Amount": fmt_money(r["Amount (cents)"]),
                                  "Type": "", "Address": "", "Relationship": r["Tool 1 note"]}
                                 for _, r in over.iterrows()])
            edited = st.data_editor(
                base, key="grantees", hide_index=True, disabled=["Grant Recipient", "Amount"],
                column_config={"Type": st.column_config.SelectboxColumn("Type", options=["Individual", "Organization"])})
            for rec in edited.to_dict("records"):
                inputs.grantee_details[rec["Grant Recipient"]] = {
                    "Type": rec.get("Type") or "", "Address": rec.get("Address") or "",
                    "Relationship": rec.get("Relationship") or ""}

    rep = build_report(df, inputs, tax_year, pre)

    # ---------------- Step 3: outputs ----------------
    st.header("Step 3 — Results")
    nb = sum(c.severity == SEV_BLOCKER for c in rep.checks)
    nr = sum(c.severity == SEV_REVIEW for c in rep.checks)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total revenue (line 9)", fmt_whole(rep.part1_dollars["9"]))
    m2.metric("Total expenses (line 17)", fmt_whole(rep.part1_dollars["17"]))
    m3.metric("Gross receipts (Item L)", fmt_whole(rep.part1_dollars["L"]))
    m4.metric("Checks", f"{nb} blocker / {nr} review")
    if nb:
        st.error(f"{nb} blocker(s) — resolve before filing. See the Filing checks tab.")

    tabs = st.tabs(["990-EZ entry sheet", "Monthly trend", "Functional & 990 detail", "Schedule O",
                    "Schedule B / G / A", "1099-NEC", "Filing checks", "Transactions"])
    with tabs[0]:
        st.subheader(rep.title)
        st.caption("Whole dollars. Totals (5c, 6d, 7c, 9, 17, 18, 21, L) are computed from the rounded entries so the form foots.")
        st.markdown("**Heading items (above Part I)**")
        st.dataframe(rep.entry_heading, hide_index=True)
        st.markdown(f"**{PART_I_TITLE}**")
        st.dataframe(display_frame(rep.entry_part1, whole_cols=["Amount ($)"]), hide_index=True)
        st.markdown("**Part II**")
        st.dataframe(display_frame(rep.entry_part2, whole_cols=["(A) Beginning of year ($)", "(B) End of year ($)"]),
                     hide_index=True)
        st.markdown("**Part III**")
        st.dataframe(display_frame(rep.entry_part3, whole_cols=["Grants ($)", "Expenses ($)"]), hide_index=True)
        st.markdown("**Parts IV–VI — items the bank data can answer**")
        st.dataframe(rep.entry_other, hide_index=True)
        with st.expander("Part I detail (cents)"):
            st.dataframe(display_frame(rep.part1_detail, money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"]),
                         hide_index=True)
        if not rep.ticket_split_table.empty:
            with st.expander("Ticket split applied"):
                st.dataframe(display_frame(rep.ticket_split_table, money_cols=[
                    "Line 6b gross", "Contribution portion moved to line 1", "Remaining on line 6b"]), hide_index=True)
    with tabs[1]:
        st.dataframe(display_frame(rep.monthly_trend, money_cols=[MONTH_ABBR[i] for i in range(1, 13)] + ["Annual total"]),
                     hide_index=True)
    with tabs[2]:
        st.dataframe(display_frame(rep.functional_totals, money_cols=["Amount"]), hide_index=True)
        with st.expander("Functional expenses by 990-EZ line and Form 990 line detail"):
            st.dataframe(display_frame(rep.functional_by_line, money_cols=[c for c in rep.functional_by_line.columns
                                                                            if c != "990-EZ line"]), hide_index=True)
            st.dataframe(display_frame(rep.form990_line_detail, money_cols=["Amount"]), hide_index=True)
    with tabs[3]:
        st.markdown("**Line 8 — Other revenue**")
        st.dataframe(display_frame(rep.sched_o_line8, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Line 10 — Grants by recipient**")
        st.dataframe(display_frame(rep.sched_o_line10, money_cols=["Amount"]), hide_index=True)
        st.markdown(f"**Grantees over ${GRANT_LISTING_THRESHOLD:,}**")
        st.dataframe(display_frame(rep.sched_o_grantees_over, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Line 16 — Other expenses**")
        st.dataframe(display_frame(rep.sched_o_line16, money_cols=["Amount"]), hide_index=True)
        for k, v in rep.sched_o_text.items():
            st.write(f"**{k}:** {v or '(none entered)'}")
    with tabs[4]:
        t = rep.sched_b_thresholds
        st.markdown(f"**Schedule B** — general rule {fmt_money(t['general_cents'])}; special rule (33⅓% support test) "
                    f"greater of $5,000 or 2% of line 1 = {fmt_money(t['special_cents'])}.")
        st.dataframe(display_frame(rep.sched_b, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Schedule G**")
        st.dataframe(display_frame(rep.sched_g, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Schedule A support (this year)**")
        st.dataframe(display_frame(rep.sched_a, money_cols=["Amount (cents)"], whole_cols=["Whole dollars"]), hide_index=True)
        st.markdown(f"**Part V line 35a** — Journal ads revenue {fmt_money(rep.ubi['journal_ads_cents'])}")
        st.markdown("**Eligibility**")
        st.dataframe(display_frame(rep.eligibility, money_cols=["Amount"]), hide_index=True)
    with tabs[5]:
        st.markdown(f"Threshold **{rep.nec_info['threshold']}** — {rep.nec_info['threshold_note']}")
        st.info(rep.nec_info["reminders"])
        st.dataframe(display_frame(rep.nec, money_cols=["Amount"]), hide_index=True)
    with tabs[6]:
        st.dataframe(display_frame(checks_frame(rep.checks), money_cols=["Amount"]), hide_index=True)
        with st.expander("Transactions behind each check"):
            st.dataframe(display_frame(check_detail_frame(rep), money_cols=["Amount"]), hide_index=True)
    with tabs[7]:
        st.dataframe(transactions_export(rep.transactions), hide_index=True)

    st.header("Step 4 — Download")
    c1, c2, c3 = st.columns(3)
    with c1:
        if OPENPYXL_ERROR:
            st.error(OPENPYXL_ERROR)
        else:
            st.download_button("Excel workbook (.xlsx)", data=build_excel(rep),
                               file_name=f"FAOA_Form_990-EZ_{tax_year}.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with c2:
        st.download_button("Text report (.txt)", data=build_text_report(rep).encode("utf-8"),
                           file_name=f"FAOA_Form_990-EZ_Annual_Report_{tax_year}.txt", mime="text/plain")
    with c3:
        st.download_button("Combined transactions (.csv)", data=build_csv(rep),
                           file_name=f"FAOA_Combined_Transactions_{tax_year}.csv", mime="text/csv")


if __name__ == "__main__":
    main()
