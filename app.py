# app.py
#
# FAOA Tool 2 — Annual Form 990-EZ Transcription Report
#
# What this app does
# - Ingests the monthly CSVs produced by FAOA Tool 1 (one per BANK STATEMENT PERIOD, e.g. the
#   "July" file runs June 22 – July 17), including older-format files from the old Tool 1.
# - Assigns rows to the tax year by transaction Date, flags duplicates across files, coverage
#   gaps and other-year rows, and lets the treasurer exclude rows (with a required reason).
# - Produces a Form 990-EZ transcription sheet in form order (whole dollars, footing exactly as
#   the form computes), Notes to the Treasurer (blockers, review items, CPA items, attachments,
#   deadlines, eligibility), and supporting detail (Part I in cents, statement-period trend,
#   Part III, Schedules O/B/G/A/L support, 1099-NEC, functional totals).
# - Exports an Excel workbook, a plain-text report and a combined transactions CSV.
#
# Notes
# - Nothing is stored. All processing is in memory.
# - Calculation logic lives in pure functions (no Streamlit calls) so it can be tested.
# - Line wording follows the 2025 Form 990-EZ; compare with the 2026 form and update constants.
# - Form 990-EZ only. Form 1023 columns from older Tool 1 files are read once (for the older-format
#   grant fix) and then dropped.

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
# CONSTANTS — form layout, mappings, thresholds, labels, dates
# =============================================================================

APP_NAME = "FAOA Form 990-EZ Annual Report"
REPORT_TITLE_TEMPLATE = "FAOA Form 990-EZ — Tax Year {year}"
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
OLDER_1023_COLUMNS = [
    "IRS Category (1023)", "IRS Category Code (1023)",
    "IRS Category Label (1023)", "Itemization Label (1023)",
]
# Columns the old Tool 1 never produced (what older-format months cannot support)
OLDER_MISSING_COLUMNS = ["Grant Recipient", "1099-NEC Payee", "Program Service (Part III)", "Form 990-EZ Line"]
FORMAT_CURRENT, FORMAT_OLDER = "current", "older"
TOOL2_COLUMNS = ["Source File", "Row ID", "File Format", "Used in Totals", "Exclusion Reason", "Tool 2 Notes"]
EXPORT_COLUMNS = CURRENT_COLUMNS + TOOL2_COLUMNS
LABEL_COLUMNS = ["Itemization Label (990)", "Itemization Label (Common)", "Itemization Preset"]

# --- Form 990-EZ Part I -------------------------------------------------------
EZ_REVENUE_LINES = ["1", "2", "3", "4", "5a", "6a", "6b", "7a", "8"]
EZ_EXPENSE_LINES = ["6c", "10", "11", "12", "13", "14", "15", "16"]
EZ_LINE17_LINES = ["10", "11", "12", "13", "14", "15", "16"]  # 6c is NOT in line 17
EZ_OTHER_CHANGES_LINE = "20"                                   # not revenue, not expense
EZ_DATA_LINES = EZ_REVENUE_LINES + EZ_EXPENSE_LINES + [EZ_OTHER_CHANGES_LINE]
EZ_MANUAL_LINES = ["5b", "7b", "19"]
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
    "20": "Other changes in net assets",
}
PART_I_TITLE = "Part I — Revenue, Expenses, and Changes in Net Assets or Fund Balances"
HEADING_LABELS = {
    "G": "Accounting Method",
    "H": "Check if the organization is not required to attach Schedule B (Form 990)",
    "J": "Tax-exempt status (check only one)",
    "L": EZ_LINE_LABELS["L"],
}
ORG_ACCOUNTING_METHOD = "Cash"
ORG_EXEMPT_STATUS = "501(c)(3)"
LINE_6B_PAREN_LABEL = ("6b parenthetical — contributions from fundraising events reported on line 1 "
                       "(the \"not including $___\" amount)")

# --- Part II ------------------------------------------------------------------
PART_II_TITLE = "Part II — Balance Sheets"
PART_II_ORDER = ["22", "23", "24", "25", "26", "27"]
PART_II_LABELS = {
    "22": "Cash, savings, and investments",
    "23": "Land and buildings",
    "24": "Other assets (describe in Schedule O)",
    "25": "Total assets",
    "26": "Total liabilities (describe in Schedule O)",
    "27": "Net assets or fund balances (line 27 of column (B) must agree with line 21)",
}
DEFAULT_BANK_ACCOUNTS = ["Checking", "Navy Federal savings"]

# --- Part III -----------------------------------------------------------------
PART_III_TITLE = "Part III — Statement of Program Service Accomplishments"
PART_III_PURPOSE_LABEL = "What is the organization's primary exempt purpose?"
PART_III_LINE_LABELS = {
    "28": "Program service accomplishment (expenses on line 28a)",
    "29": "Program service accomplishment (expenses on line 29a)",
    "30": "Program service accomplishment (expenses on line 30a)",
    "31": "Other program services (describe in Schedule O) (expenses on line 31a)",
    "32": "Total program service expenses (add lines 28a through 31a)",
}
PART_III_TOP_LINES = ["28", "29", "30"]
BLANK_PROGRAM_SERVICE = "(no program service)"
# Explanations shown next to specific programs (matched by substring of the program name)
PROGRAM_NOTES = {
    "Bridge": ("Includes payments to Your Next Jump (Tim Lo), the career-transition provider — these are the "
               "FAO Bridge Program, a core program."),
    "Shine": ("FAO Shine Spouse Grants is its own program (grants to individuals); its grants are also on "
              "line 10 and listed in Schedule O."),
}

# Program services — used ONLY to infer older-format rows; grouping uses whatever values appear.
DEFAULT_PROGRAM_SERVICE = "Other program services"
# Keyword rules (first match wins). Approximates Tool 1's infer_program_service.
PROGRAM_SERVICE_INFERENCE_RULES: List[Tuple[Tuple[str, ...], str]] = [
    (("journal",), "FAOA Journal"),
    (("shine",), "FAO Shine Spouse Grants"),
    (("scholarship", "pme", "award"), "Scholarships & PME Awards"),
    (("bridge", "your next jump"), "FAO Bridge Program"),
    (("outreach", "recruit", "website", "newsletter", "membership drive"), "Member Outreach"),
    (("chapter", "member event", "luncheon", "reception", "social", "event"), "Chapter & Member Events"),
]

# --- Part IV ------------------------------------------------------------------
PART_IV_TITLE = "Part IV — List of Officers, Directors, Trustees, and Key Employees"
PART_IV_COLUMNS = {
    "a": "(a) Name and title",
    "b": "(b) Average hours per week devoted to position",
    "c": "(c) Reportable compensation (Forms W-2/1099-MISC/1099-NEC) (if not paid, enter -0-)",
    "d": "(d) Health benefits, contributions to employee benefit plans, and deferred compensation",
    "e": "(e) Estimated amount of other compensation",
}
CHIEF_OF_STAFF_NAME = "Kate McGrath"

# --- Parts V and VI (form order). kind: yn = Yes/No, amount = whole dollars, text = free text ---
PART_V_TITLE = "Part V — Other Information"
PART_VI_TITLE = "Part VI — Section 501(c)(3) Organizations Only"
PART_V_VI_QUESTIONS: List[Tuple[str, str, str]] = [
    ("33", "Did the organization engage in any significant activity not previously reported to the IRS? If \"Yes,\" "
           "provide a detailed description of each activity in Schedule O", "yn"),
    ("34", "Were any significant changes made to the governing documents? If \"Yes,\" attach a conformed copy of the "
           "amended documents if they reflect a change to the organization's name. Otherwise, explain the change on "
           "Schedule O", "yn"),
    ("35a", "Did the organization have unrelated business gross income of $1,000 or more during the year from "
            "business activities (such as those reported on lines 2, 6a, and 7a, among others)?", "yn"),
    ("35b", "If \"Yes\" to line 35a, has the organization filed a Form 990-T for the year? If \"No,\" provide an "
            "explanation on Schedule O", "yn"),
    ("35c", "Was the organization a section 501(c)(4), 501(c)(5), or 501(c)(6) organization subject to section 6033(e) "
            "notice, reporting, and proxy tax requirements during the year? If \"Yes,\" complete Schedule C, Part III",
     "yn"),
    ("36", "Did the organization undergo a liquidation, dissolution, termination, or significant disposition of net "
           "assets during the year? If \"Yes,\" complete applicable parts of Schedule N", "yn"),
    ("37a", "Enter amount of political expenditures, direct or indirect, as described in the instructions", "amount"),
    ("37b", "Did the organization file Form 1120-POL for this year?", "yn"),
    ("38a", "Did the organization borrow from, or make any loans to, any officer, director, trustee, or key employee; "
            "or were any such loans made in a prior year and still outstanding at the end of the tax year covered by "
            "this return?", "yn"),
    ("38b", "If \"Yes,\" complete Schedule L, Part II, and enter the total amount involved", "amount"),
    ("39a", "Section 501(c)(7) organizations. Enter: Initiation fees and capital contributions included on line 9",
     "amount"),
    ("39b", "Section 501(c)(7) organizations. Enter: Gross receipts, included on line 9, for public use of club "
            "facilities", "amount"),
    ("40a-4911", "Section 501(c)(3) organizations. Enter amount of tax imposed on the organization during the year "
                 "under: section 4911", "amount"),
    ("40a-4912", "Section 501(c)(3) organizations. Enter amount of tax imposed on the organization during the year "
                 "under: section 4912", "amount"),
    ("40a-4955", "Section 501(c)(3) organizations. Enter amount of tax imposed on the organization during the year "
                 "under: section 4955", "amount"),
    ("40b", "Section 501(c)(3), 501(c)(4), and 501(c)(29) organizations. Did the organization engage in any section "
            "4958 excess benefit transaction during the year, or did it engage in an excess benefit transaction in a "
            "prior year that has not been reported on any of its prior Forms 990 or 990-EZ? If \"Yes,\" complete "
            "Schedule L, Part I", "yn"),
    ("40c", "Section 501(c)(3), 501(c)(4), and 501(c)(29) organizations. Enter amount of tax imposed on organization "
            "managers or disqualified persons during the year under sections 4912, 4955, and 4958", "amount"),
    ("40d", "Section 501(c)(3), 501(c)(4), and 501(c)(29) organizations. Enter amount of tax on line 40c reimbursed "
            "by the organization", "amount"),
    ("40e", "All organizations. At any time during the tax year, was the organization a party to a prohibited tax "
            "shelter transaction? If \"Yes,\" complete Form 8886-T", "yn"),
    ("41", "List the states with which a copy of this return is filed", "text"),
    ("42a", "The organization's books are in care of: (name); Telephone no.; Located at; ZIP + 4", "text"),
    ("42b", "At any time during the calendar year, did the organization have an interest in or a signature or other "
            "authority over a financial account in a foreign country (such as a bank account, securities account, or "
            "other financial account)? If \"Yes,\" enter the name of the foreign country", "yn"),
    ("42c", "At any time during the calendar year, did the organization maintain an office outside the United "
            "States? If \"Yes,\" enter the name of the foreign country", "yn"),
    ("43", "Section 4947(a)(1) nonexempt charitable trusts filing Form 990-EZ in lieu of Form 1041—check here and "
           "enter the amount of tax-exempt interest received or accrued during the tax year", "text"),
    ("44a", "Did the organization maintain any donor advised funds during the year? If \"Yes,\" Form 990 must be "
            "completed instead of Form 990-EZ", "yn"),
    ("44b", "Did the organization operate one or more hospital facilities during the year? If \"Yes,\" Form 990 must "
            "be completed instead of Form 990-EZ", "yn"),
    ("44c", "Did the organization receive any payments for indoor tanning services during the year?", "yn"),
    ("44d", "If \"Yes\" to line 44c, has the organization filed a Form 720 to report these payments? If \"No,\" "
            "provide an explanation in Schedule O", "yn"),
    ("45a", "Did the organization have a controlled entity within the meaning of section 512(b)(13)?", "yn"),
    ("45b", "Did the organization receive any payment from or engage in any transaction with a controlled entity "
            "within the meaning of section 512(b)(13)? If \"Yes,\" Form 990 and Schedule R may need to be completed "
            "instead of Form 990-EZ", "yn"),
    ("46", "Did the organization engage, directly or indirectly, in political campaign activities on behalf of or in "
           "opposition to candidates for public office? If \"Yes,\" complete Schedule C, Part I", "yn"),
    ("47", "Did the organization engage in lobbying activities or have a section 501(h) election in effect during "
           "the tax year? If \"Yes,\" complete Schedule C, Part II", "yn"),
    ("48", "Is the organization a school as described in section 170(b)(1)(A)(ii)? If \"Yes,\" complete Schedule E",
     "yn"),
    ("49a", "Did the organization make any transfers to an exempt non-charitable related organization?", "yn"),
    ("49b", "If \"Yes,\" was the related organization a section 527 organization?", "yn"),
    ("50", "Complete this table for the organization's five highest compensated employees (other than officers, "
           "directors, trustees, and key employees) who each received more than $100,000 of compensation from the "
           "organization. If there is none, enter \"None.\"", "text"),
    ("50f", "Total number of other employees paid over $100,000", "text"),
    ("51", "Complete this table for the organization's five highest compensated independent contractors who each "
           "received more than $100,000 of compensation from the organization. If there is none, enter \"None.\"",
     "text"),
    ("51d", "Total number of other independent contractors each receiving over $100,000", "text"),
    ("52", "Did the organization complete Schedule A? Note: All section 501(c)(3) organizations must attach a "
           "completed Schedule A", "yn"),
]
PART_VI_FIRST_LINE = "47"
# Sub-questions that only need an answer when the parent is "Yes"
CONDITIONAL_QUESTIONS = {"35b": "35a", "38b": "38a", "44d": "44c", "49b": "49a"}
# "Yes" answers that trigger an attachment or form
ANSWER_ATTACHMENTS = {
    "35c": "Schedule C, Part III", "36": "Schedule N", "38a": "Schedule L, Part II", "40b": "Schedule L, Part I",
    "40e": "Form 8886-T", "46": "Schedule C, Part I", "47": "Schedule C, Part II", "48": "Schedule E",
}
SUGGESTED_LINES = ["35a", "38a", "38b", "40b", "41", "51", "52"]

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

# Older-format fix: old Tool 1 left the expense line blank for its category 15 (grants paid)
OLDER_GRANT_CATEGORY = "15"
OLDER_GRANT_990_EXPENSE_LINE = "2 - Grants and other assistance to domestic individuals"

# --- Itemization labels with special meaning (exact Tool 1 text, en-dashes included) ---
LABEL_LINE20_REPAYMENT = "Repayment of prior-year funds – former officer"
LABEL_CHIEF_OF_STAFF = "Contractor – Chief of Staff (1099-NEC)"
LABEL_YOUR_NEXT_JUMP = "FAO Bridge Program – Your Next Jump (Tim Lo)"
LABEL_SHINE_GRANT = "Grant – FAO Shine Spouse"
LABEL_VA_SCC = "State filing fees – Virginia SCC"
LABEL_JOURNAL_ADS = "Journal ads"
LABEL_INTEREST = "Interest on Savings"
LABEL_GALA_SPONSORSHIP = "Fundraising Event – Gala (sponsorship)"

LINE20_DRAFT_EXPLANATION = (
    "Repayment by a former officer of association funds taken for personal use in prior years. The current board "
    "discovered the matter in 2026 and the former officer repaid the amount owed. [Add the years involved and the "
    "board's action.]")

# Software / subscription detection for the CPA note and the old QuickBooks tagging
SOFTWARE_KEYWORDS = ("software", "subscription", "quickbooks", "newsletter", "mailchimp", "constant contact",
                     "zoom", "google workspace", "microsoft 365", "wild apricot")
QUICKBOOKS_KEYWORD = "quickbooks"
# Descriptions that look like money moving between accounts (not processor payouts like "PAYPAL TRANSFER DUES")
TRANSFER_PATTERN = r"\b(?:transfer|xfer)\s+(?:to|from)\b|\binternal transfer\b"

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

# --- Coverage checks ----------------------------------------------------------
GAP_REVIEW_DAYS = 10         # quiet stretch between consecutive files worth a look (one combined review note)
GAP_BLOCKER_DAYS = 20        # longer than this between files -> likely a missing statement (blocker)
YEAR_EDGE_TOLERANCE_DAYS = 7  # how close the data must come to Jan 1 / Dec 31

# --- Notes: groups and severities ---------------------------------------------
GROUP_BLOCKERS = "1. Blockers before filing"
GROUP_REVIEW = "2. Review items"
GROUP_CPA = "3. Discuss with CPA"
GROUP_ATTACH = "4. Attach to the return"
GROUP_DEADLINES = "5. Deadlines (verify current year)"
GROUP_ELIGIBILITY = "6. Eligibility"
GROUP_INFO = "7. For information"
GROUP_ORDER = [GROUP_BLOCKERS, GROUP_REVIEW, GROUP_CPA, GROUP_ATTACH, GROUP_DEADLINES, GROUP_ELIGIBILITY, GROUP_INFO]

SEV_BLOCKER, SEV_REVIEW, SEV_CPA, SEV_REQUIRED, SEV_OK, SEV_INFO = (
    "Blocker", "Review", "Discuss", "Required", "OK", "Info")
SEVERITY_ORDER = {SEV_BLOCKER: 0, SEV_REVIEW: 1, SEV_CPA: 2, SEV_REQUIRED: 3, SEV_OK: 4, SEV_INFO: 5}

INVALID_CODE = "?"

EXCL_OTHER_YEAR = "Other tax year"
EXCL_TREASURER = "Treasurer exclusion"
EXCL_DUPLICATE = "Duplicate copy"
EXCL_UNPARSEABLE = "Unparseable"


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
    try:
        if isinstance(x, float) and pd.isna(x):
            return 0
    except Exception:  # noqa: BLE001
        pass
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


def _c2d(c) -> float:
    return int(c) / 100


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


def derive_990ez_line(rev_code: str, exp_code: str, labels: Iterable[str]) -> str:
    """Tool 2 derivation: the former-officer repayment label is line 20 (blank Form 990 lines by design);
    everything else follows Tool 1's to_990ez_line."""
    labels = list(labels)
    if norm_label(LABEL_LINE20_REPAYMENT) in {norm_label(x) for x in labels}:
        return EZ_OTHER_CHANGES_LINE
    return to_990ez_line(rev_code, exp_code, labels)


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
    except Exception:  # noqa: BLE001
        return None


def fmt_date(d: Optional[dt.date]) -> str:
    return f"{d.month}/{d.day}/{d.year}" if d else ""


def coerce_bool(value) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def next_business_day(d: dt.date) -> dt.date:
    """Roll a Saturday/Sunday due date to Monday (federal holidays are not handled — verify)."""
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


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
    """1099-NEC due to recipients and the IRS: January 31 of the following year (next business day)."""
    return next_business_day(dt.date(tax_year + 1, 1, 31))


def return_due_date(tax_year: int) -> dt.date:
    """Form 990-EZ (calendar year): 15th day of the 5th month after year-end (next business day)."""
    return next_business_day(dt.date(tax_year + 1, 5, 15))


def extended_due_date(tax_year: int) -> dt.date:
    """With Form 8868: automatic 6-month extension to the 15th day of the 11th month (next business day)."""
    return next_business_day(dt.date(tax_year + 1, 11, 15))


def fmt_long_date(d: dt.date) -> str:
    return f"{d.strftime('%A, %B')} {d.day}, {d.year}"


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


def _periods_str(periods: Iterable[str]) -> str:
    ps = sorted({str(p) for p in periods if p and p != "?"})
    return ", ".join(ps)


def _months_str(months: Iterable[int]) -> str:
    ms = sorted({int(m) for m in months if m and 1 <= int(m) <= 12})
    return ", ".join(MONTH_ABBR[m] for m in ms)


def unique_names(names: List[str]) -> List[str]:
    """Make uploaded file names unique ('x.csv', 'x.csv (2)') so Row IDs stay unique."""
    seen: Dict[str, int] = {}
    out = []
    for n in names:
        if n in seen:
            seen[n] += 1
            out.append(f"{n} ({seen[n]})")
        else:
            seen[n] = 1
            out.append(n)
    return out


# =============================================================================
# INGEST — read, older-format conversion, duplicate periods, normalization
# =============================================================================

@dataclass
class LoadedFile:
    name: str
    df: pd.DataFrame
    is_older: bool
    year_months: List[Tuple[int, int]]
    error: str = ""
    missing_columns: List[str] = field(default_factory=list)
    encoding_note: str = ""


def read_monthly_csv(data: bytes, filename: str) -> LoadedFile:
    """Read one Tool 1 CSV (current or older format) into the current column layout. Pure."""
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

    is_older = ("Form 990-EZ Line" not in raw.columns) or ("IRS Category (1023)" in raw.columns)

    # Older files: keep the old category only for the grant fix below, then drop every 1023 column.
    cat = pd.Series([""] * len(raw), index=raw.index, dtype=object)
    if "IRS Category (1023)" in raw.columns:
        cat = raw["IRS Category (1023)"].map(lambda s: _numeric_part(str(s).strip()))
    if "IRS Category Code (1023)" in raw.columns:
        code = raw["IRS Category Code (1023)"].map(lambda s: _numeric_part(str(s).strip()))
        cat = cat.where(cat != "", code)
    raw = raw.drop(columns=[c for c in OLDER_1023_COLUMNS if c in raw.columns])

    missing = [c for c in CURRENT_COLUMNS if c not in raw.columns]
    for c in missing:
        raw[c] = ""
    df = raw[CURRENT_COLUMNS].copy()
    for c in CURRENT_COLUMNS:
        df[c] = df[c].astype(str).str.strip()
    df["Source File"] = filename
    df["Row ID"] = [f"{filename}#{i + 2}" for i in range(len(df))]  # CSV line number (header is line 1)
    df["File Format"] = FORMAT_OLDER if is_older else FORMAT_CURRENT
    df["Used in Totals"] = ""
    df["Exclusion Reason"] = ""
    df["Tool 2 Notes"] = ""
    df["_cat_older"] = cat.astype(str).values

    yms = []
    y = pd.to_numeric(df["Year"], errors="coerce")
    m = pd.to_numeric(df["Month"], errors="coerce")
    for yy, mm in sorted({(int(a), int(b)) for a, b in zip(y, m) if pd.notna(a) and pd.notna(b)}):
        yms.append((yy, mm))
    return LoadedFile(filename, df, is_older, yms,
                      missing_columns=[c for c in missing if not (is_older and c in OLDER_MISSING_COLUMNS)],
                      encoding_note=enc_note)


def find_duplicate_months(files: List[LoadedFile]) -> Dict[Tuple[int, int], List[str]]:
    seen: Dict[Tuple[int, int], List[str]] = {}
    for f in files:
        for ym in f.year_months:
            seen.setdefault(ym, []).append(f.name)
    return {k: v for k, v in seen.items() if len(v) > 1}


def combine_files(files: List[LoadedFile], keep: Optional[Dict[Tuple[int, int], str]] = None
                  ) -> Tuple[pd.DataFrame, List[Tuple[int, int]]]:
    """Concatenate files; for a Year/Month uploaded twice keep only the chosen file's rows.

    Returns (combined_df, unresolved_duplicate_periods)."""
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
        return pd.DataFrame(columns=EXPORT_COLUMNS + ["_cat_older"]), unresolved
    return pd.concat(parts, ignore_index=True), unresolved


def prepare_transactions(df: pd.DataFrame) -> pd.DataFrame:
    """Parse amounts/dates/codes, apply older-format conversions, derive 990-EZ lines. Pure."""
    df = df.copy().reset_index(drop=True)
    n = len(df)
    notes: List[List[str]] = [[] for _ in range(n)]
    if "_cat_older" not in df.columns:
        df["_cat_older"] = ""
    for c in EXPORT_COLUMNS:
        if c not in df.columns:
            df[c] = ""

    y = pd.to_numeric(df["Year"], errors="coerce")
    m = pd.to_numeric(df["Month"], errors="coerce")
    ok = y.notna() & m.notna() & (y % 1 == 0) & (m % 1 == 0) & m.between(1, 12)
    df["_ym_ok"] = ok.values
    df["_year"] = y.where(ok, 0).astype(int).values
    df["_month"] = m.where(ok, 0).astype(int).values
    df["_period"] = [f"{yy}-{mm:02d}" if o else "?" for yy, mm, o in zip(df["_year"], df["_month"], df["_ym_ok"])]

    cents = [to_cents(v) for v in df["Amount"]]
    df["_amount_ok"] = [c is not None for c in cents]
    df["_cents"] = [c if c is not None else 0 for c in cents]

    dates = [parse_date(v) for v in df["Date"]]
    df["_date"] = pd.Series(dates, index=df.index, dtype=object)
    df["_date_ok"] = [d is not None for d in dates]

    df["_older"] = df["File Format"].eq(FORMAT_OLDER)
    df["_rev990"] = df["Form 990 Revenue Line"].map(parse_line_code)
    df["_exp990"] = df["Form 990 Expense Line"].map(parse_line_code)
    df["_nfi"] = df["Needs Further Investigation"].map(coerce_bool)
    df["_sponsorship"] = df["Potential Sponsorship"].map(coerce_bool)
    for c in LABEL_COLUMNS:
        df["_n:" + c] = df[c].map(norm_label)

    # Older-format fix: grants paid (old category 15) left with a blank expense line.
    df["_older_grant_fix"] = False
    fix = (df["_older"] & (df["_cents"] < 0) & (df["_exp990"] == "") & (df["_rev990"] == "")
           & (df["_cat_older"].astype(str) == OLDER_GRANT_CATEGORY))
    for i in df.index[fix]:
        df.at[i, "Form 990 Expense Line"] = OLDER_GRANT_990_EXPENSE_LINE
        df.at[i, "_exp990"] = "2"
        df.at[i, "_older_grant_fix"] = True
        notes[i].append("Older-format grant (old category 15): Form 990 expense line set to 2")

    # 990-EZ line: older format -> derive; current -> use Tool 1's value (derive only if blank, flag differences)
    ez_out, derived_current, mismatch = [], [], []
    given = df["Form 990-EZ Line"].map(parse_line_code)
    for i in range(n):
        labels = [df.at[i, c] for c in LABEL_COLUMNS]
        derived = derive_990ez_line(df.at[i, "_rev990"], df.at[i, "_exp990"], labels)
        dc, mm_ = False, False
        if df.at[i, "_older"]:
            ez = derived
            if derived:
                df.at[i, "Form 990-EZ Line"] = f"{derived} - {EZ_SHORT_LABELS.get(derived, '')}"
                notes[i].append("990-EZ line derived from Form 990 line (older-format file)")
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
    df["_on_line20"] = df["_ez"].eq(EZ_OTHER_CHANGES_LINE)
    df["_expense_type"] = df["_on_exp_line"] | (~df["_on_rev_line"] & ~df["_on_line20"] & (df["_cents"] < 0))
    # Amount as reported on the form: revenue lines = deposit amount; expense lines = withdrawal amount;
    # line 20 = signed change (deposit +). Signed so refunds/chargebacks net against their line.
    df["_report_cents"] = [-c if e else c for c, e in zip(df["_cents"], df["_expense_type"])]

    df["Form 990 Functional Category"] = df["Form 990 Functional Category"].astype(str).str.strip()
    df["_program"] = df["_expense_type"] & df["Form 990 Functional Category"].eq("Program")

    # Older format: infer Program Service (Part III) for Program expenses.
    df["_ps_inferred"] = False
    infer = df["_older"] & df["_program"] & (df["Program Service (Part III)"].str.strip() == "")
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
    # Defaults until apply_scope runs
    df["_in_year"] = True
    df["_used"] = df["_amount_ok"] & df["_ym_ok"]
    df["_excl_reason"] = ""
    df["_excl_type"] = ""
    df["_dup_group"] = 0
    return df


def has_label(df: pd.DataFrame, label: str) -> pd.Series:
    target = norm_label(label)
    mask = pd.Series(False, index=df.index)
    for c in LABEL_COLUMNS:
        mask |= df["_n:" + c] == target
    return mask


def label_contains(df: pd.DataFrame, keywords: Iterable[str], include_description: bool = False) -> pd.Series:
    mask = pd.Series(False, index=df.index)
    cols = ["_n:" + c for c in LABEL_COLUMNS]
    for c in cols:
        for k in keywords:
            mask |= df[c].str.contains(k, regex=False)
    if include_description:
        desc = df["Description"].astype(str).str.lower()
        for k in keywords:
            mask |= desc.str.contains(k, regex=False)
    return mask


def candidate_tax_years(df: pd.DataFrame) -> List[int]:
    years = {d.year for d, ok in zip(df["_date"], df["_date_ok"]) if ok}
    years |= {int(y) for y, ok in zip(df["_year"], df["_ym_ok"]) if ok}
    return sorted(years)


def default_tax_year(df: pd.DataFrame) -> int:
    """DEFAULT_TAX_YEAR if any row is dated in it; otherwise the year with the most dated rows."""
    counts: Dict[int, int] = {}
    for d, ok in zip(df["_date"], df["_date_ok"]):
        if ok:
            counts[d.year] = counts.get(d.year, 0) + 1
    if DEFAULT_TAX_YEAR in counts or not counts:
        return DEFAULT_TAX_YEAR
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _dup_key(row) -> Tuple[str, str, int]:
    d = row["_date"]
    date_key = d.isoformat() if isinstance(d, dt.date) else str(row["Date"]).strip()
    desc = re.sub(r"\s+", " ", str(row["Description"]).strip().lower())
    return date_key, desc, int(row["_cents"])


def apply_scope(df: pd.DataFrame, tax_year: int, include_other_year: bool = False,
                exclusions: Optional[Dict[str, str]] = None, exclude_duplicate_copies: bool = False
                ) -> Tuple[pd.DataFrame, pd.DataFrame, List[str]]:
    """Decide which rows count toward the tax year. Pure.

    - Rows are assigned to the tax year by Date (statement periods straddle months and years).
    - Other-year rows are excluded unless include_other_year.
    - Treasurer exclusions {Row ID: reason} apply only with a non-blank reason (blank -> returned as ignored).
    - Duplicate transactions (same Date + Description + Amount) appearing in more than one file are grouped;
      with exclude_duplicate_copies the copies outside the earliest file are excluded.

    Returns (df, duplicate_table, ignored_exclusion_row_ids)."""
    df = df.copy()
    exclusions = exclusions or {}
    n = len(df)
    base = (df["_amount_ok"] & df["_ym_ok"]).tolist()
    in_year = [(d.year == tax_year) if ok else (int(y) == tax_year)
               for d, ok, y in zip(df["_date"], df["_date_ok"], df["_year"])]
    df["_in_year"] = in_year
    reason = [""] * n
    etype = [""] * n
    for i in range(n):
        if not base[i]:
            what = "Amount" if not df.at[i, "_amount_ok"] else "Year/Month"
            reason[i], etype[i] = f"Unparseable {what} — not counted", EXCL_UNPARSEABLE
        elif not in_year[i] and not include_other_year:
            reason[i] = f"Dated {fmt_date(df.at[i, '_date']) or df.at[i, 'Date']} — outside tax year {tax_year}"
            etype[i] = EXCL_OTHER_YEAR

    ignored: List[str] = []
    rid_index = {rid: i for i, rid in enumerate(df["Row ID"])}
    for rid, why in exclusions.items():
        i = rid_index.get(rid)
        if i is None:
            continue
        if not str(why or "").strip():
            ignored.append(rid)
            continue
        if reason[i] == "":
            reason[i], etype[i] = f"Treasurer exclusion: {str(why).strip()}", EXCL_TREASURER

    # Duplicates across files, among rows still counted
    file_order = (df.groupby("Source File")["_period"].min().sort_values().index.tolist() if n else [])
    rank = {f: k for k, f in enumerate(file_order)}
    groups: Dict[Tuple, List[int]] = {}
    for i in range(n):
        if base[i] and reason[i] == "" and df.at[i, "_cents"] != 0:
            groups.setdefault(_dup_key(df.loc[i]), []).append(i)
    dup_gid = [0] * n
    dup_rows = []
    gid = 0
    for key, idxs in groups.items():
        files = sorted({df.at[i, "Source File"] for i in idxs}, key=lambda f: rank.get(f, 999))
        if len(files) < 2:
            continue
        gid += 1
        keep_file = files[0]
        for i in idxs:
            dup_gid[i] = gid
            if exclude_duplicate_copies and df.at[i, "Source File"] != keep_file:
                reason[i] = f"Duplicate copy — the same transaction is counted from {keep_file}"
                etype[i] = EXCL_DUPLICATE
        used_files = {df.at[i, "Source File"] for i in idxs if reason[i] == ""}
        first = df.loc[idxs[0]]
        dup_rows.append({
            "Group": gid, "Date": first["Date"], "Description": first["Description"],
            "Amount": _c2d(first["_cents"]), "Files": "; ".join(files), "Copies": len(idxs),
            "Status": ("Resolved — extra copies excluded" if len(used_files) <= 1
                       else f"UNRESOLVED — counted {sum(1 for i in idxs if reason[i] == '')} times"),
        })
    df["_excl_reason"] = reason
    df["_excl_type"] = etype
    df["_dup_group"] = dup_gid
    df["_used"] = [b and r == "" for b, r in zip(base, reason)]
    df["Used in Totals"] = ["Yes" if u else "No" for u in df["_used"]]
    df["Exclusion Reason"] = reason
    dup_table = pd.DataFrame(dup_rows, columns=["Group", "Date", "Description", "Amount", "Files", "Copies", "Status"])
    return df, dup_table, ignored


def file_coverage(df: pd.DataFrame) -> pd.DataFrame:
    """One row per source file: statement period, first/last Date, rows, deposits, withdrawals, format."""
    rows = []
    for name, g in df.groupby("Source File", sort=False):
        dates = [d for d in g["_date"] if isinstance(d, dt.date)]
        good = g[g["_amount_ok"]]
        rows.append({
            "File": name,
            "Statement period (Year/Month)": _periods_str(g["_period"]),
            "First date": min(dates) if dates else None,
            "Last date": max(dates) if dates else None,
            "Rows": len(g),
            "Deposits": _c2d(good.loc[good["_cents"] > 0, "_cents"].sum()),
            "Withdrawals": _c2d(-good.loc[good["_cents"] < 0, "_cents"].sum()),
            "Format": g["File Format"].iloc[0] if len(g) else "",
            "Rows outside tax year": int((~g["_in_year"]).sum()),
            "Rows counted": int(g["_used"].sum()),
        })
    out = pd.DataFrame(rows, columns=["File", "Statement period (Year/Month)", "First date", "Last date", "Rows",
                                      "Deposits", "Withdrawals", "Format", "Rows outside tax year", "Rows counted"])
    out["_sort"] = [d if d else dt.date.max for d in out["First date"]]
    out = out.sort_values(["_sort", "File"]).drop(columns="_sort").reset_index(drop=True)
    return out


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
    line_20_adjustment: int = 0                                       # cents, added to the code-20 rows
    line_20_adjustment_explanation: str = ""
    prior_year_line_21: Optional[int] = None                          # cents; for the check only
    primary_purpose: str = ""
    program_descriptions: Dict[str, str] = field(default_factory=dict)
    program_foreign: Dict[str, bool] = field(default_factory=dict)
    grantee_details: Dict[str, Dict[str, str]] = field(default_factory=dict)  # recipient -> {Type, Address, Relationship}
    officers: List[Dict] = field(default_factory=list)  # {Name, Title, Hours, Compensation, Benefits, Other} (dollars)
    answers: Dict[str, str] = field(default_factory=dict)  # Part V/VI line -> answer text (missing -> suggestion)


@dataclass
class Note:
    group: str
    severity: str
    area: str
    title: str
    amount_cents: int = 0
    count: int = 0
    where: str = ""
    detail: str = ""
    fix: str = ""
    row_ids: List[str] = field(default_factory=list)


class NoteBook:
    """Collects Notes to the Treasurer."""

    def __init__(self, notes: Optional[List[Note]] = None):
        self.notes: List[Note] = list(notes or [])

    def add(self, group, severity, area, title, amount=0, count=0, where="", detail="", fix=""):
        self.notes.append(Note(group, severity, area, title, int(amount), int(count), where, detail, fix))

    def add_rows(self, group, severity, area, title, rows: pd.DataFrame, detail="", fix="", amount=None,
                 examples=3):
        if rows is None or len(rows) == 0:
            return
        amt = int(rows["_cents"].abs().sum()) if amount is None else int(amount)
        ex = row_examples(rows, examples)
        full = " ".join(x for x in [detail, f"Rows: {ex}." if ex else ""] if x)
        self.notes.append(Note(group, severity, area, title, amt, len(rows), where_str(rows), full, fix,
                               list(rows["Row ID"])))


def where_str(rows: pd.DataFrame) -> str:
    ps = sorted({p for p in rows["_period"] if p and p != "?"})
    if len(ps) > 4:
        return f"{ps[0]} … {ps[-1]} ({len(ps)} statement periods)"
    return ", ".join(ps)


def row_examples(rows: pd.DataFrame, n: int = 3) -> str:
    if n <= 0:
        return ""
    out = []
    for _, r in rows.head(n).iterrows():
        out.append(f"{r['Date']} \"{str(r['Description'])[:45]}\" {fmt_money(r['_cents'])} [{r['Row ID']}]")
    more = len(rows) - n
    return "; ".join(out) + (f"; and {more} more" if more > 0 else "")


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
    reconciliation: Dict[str, int]
    part3_lines: pd.DataFrame
    part3_programs: pd.DataFrame
    primary_purpose: str
    transcription: pd.DataFrame
    answers: Dict[str, str]
    suggestions: Dict[str, Dict[str, str]]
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
    sched_o_line20: pd.DataFrame
    sched_o_text: Dict[str, str]
    sched_b: pd.DataFrame
    sched_b_thresholds: Dict[str, int]
    sched_g: pd.DataFrame
    sched_a: pd.DataFrame
    sched_l: pd.DataFrame
    ubi: Dict[str, int]
    nec: pd.DataFrame
    nec_info: Dict[str, str]
    eligibility: pd.DataFrame
    coverage: pd.DataFrame
    duplicates: pd.DataFrame
    exclusions: pd.DataFrame
    notes: List[Note]
    transactions: pd.DataFrame


# =============================================================================
# CALCULATIONS — Part I, II, III and suggestions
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
    out = {}
    for code in EZ_DATA_LINES:
        out[code] = int(df.loc[df["_ez"] == code, "_report_cents"].sum())
    return out


def event_income_by_label(df: pd.DataFrame) -> pd.DataFrame:
    """Line 6b income grouped by label, with Tool 1's per-ticket value notes (Event Purpose)."""
    sub = df[df["_ez"] == "6b"]
    rows = []
    for label, g in sub.groupby("_label_any", sort=True):
        notes = sorted({s for s in g["Event Purpose"].astype(str).str.strip() if s})
        rows.append({"Label": label, "Rows": len(g), "Line 6b gross (cents)": int(g["_report_cents"].sum()),
                     "Event Purpose notes": " | ".join(notes)})
    return pd.DataFrame(rows, columns=["Label", "Rows", "Line 6b gross (cents)", "Event Purpose notes"])


def program_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Program expenses by Program Service (Part III), sorted by expense descending."""
    sub = df[df["_program"]].copy()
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
    sub = df[df["_ez"] == "10"].copy()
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
                     "Payments": len(g), "Statement periods": _periods_str(g["_period"]),
                     "Older-format rows": int(g["_older"].sum())})
    out = pd.DataFrame(rows, columns=["Grant Recipient", "Name", "Tool 1 note", "Class of activity", "Labels",
                                      "Amount (cents)", "Payments", "Statement periods", "Older-format rows"])
    return out.sort_values("Amount (cents)", ascending=False).reset_index(drop=True)


def nec_summary(df: pd.DataFrame, tax_year: int) -> pd.DataFrame:
    """Annual totals by 1099-NEC Payee (expense rows), flagged against the year's threshold."""
    thr_c, _ = nec_threshold_cents(tax_year)
    rows_ = df[df["_expense_type"] & (df["1099-NEC Payee"].str.strip() != "")]
    out = []
    for payee, g in rows_.groupby("1099-NEC Payee"):
        amt = int(g["_report_cents"].sum())
        out.append({"Payee": payee, "Payments": len(g), "Amount": _c2d(amt),
                    "Statement periods": _periods_str(g["_period"]),
                    "Labels": "; ".join(sorted(set(g["_label_any"]))),
                    "At/above threshold": "Yes — file 1099-NEC" if amt >= thr_c else "No",
                    "Over $100,000 (Part VI line 51)": "Yes" if amt > PART_VI_LINE51_THRESHOLD * 100 else ""})
    t = pd.DataFrame(out, columns=["Payee", "Payments", "Amount", "Statement periods", "Labels",
                                   "At/above threshold", "Over $100,000 (Part VI line 51)"])
    return t.sort_values("Amount", ascending=False).reset_index(drop=True)


def suggest_answers(usable: pd.DataFrame, tax_year: int) -> Dict[str, Dict[str, str]]:
    """Suggested answers for the Part V/VI lines the data can inform. Pure.

    Each value: {"answer", "why", "cpa" ("Yes"/"")}."""
    s: Dict[str, Dict[str, str]] = {}
    ads = usable[has_label(usable, LABEL_JOURNAL_ADS) & ~usable["_expense_type"]]
    ads_c = int(ads["_report_cents"].sum())
    if ads_c >= UBI_GROSS_THRESHOLD * 100:
        s["35a"] = {"answer": "Yes", "cpa": "Yes",
                    "why": (f"Journal ads revenue is {fmt_money(ads_c)} ($1,000 or more). Advertising is generally "
                            "unrelated business income unless an exception applies; if so, FAOA files Form 990-T. "
                            "Confirm with CPA.")}
    else:
        s["35a"] = {"answer": "No", "cpa": "",
                    "why": f"Journal ads revenue is {fmt_money(ads_c)} (under $1,000); no other business income in the data."}
    repay = usable[usable["_on_line20"] & has_label(usable, LABEL_LINE20_REPAYMENT)]
    repay_c = int(repay["_report_cents"].sum())
    loan_why = "No loans to or from officers, directors, trustees or key employees appear in the bank data."
    if len(repay):
        loan_why += (f" The {fmt_money(repay_c)} former-officer repayment is a repayment of funds taken, not a loan, "
                     "unless the CPA treats it as one.")
    s["38a"] = {"answer": "No", "cpa": "Yes" if len(repay) else "", "why": loan_why}
    s["38b"] = {"answer": "0", "cpa": "", "why": "No loans (see 38a)."}
    if len(repay):
        s["40b"] = {"answer": "Yes", "cpa": "Yes",
                    "why": (f"The {fmt_money(repay_c)} repayment relates to funds a former officer took for personal "
                            "use. A person in an officer role within the prior 5 years is a disqualified person, so "
                            "this is likely an excess benefit transaction not reported on earlier returns — attach "
                            "Schedule L, Part I. Repayment is the correction (generally the amount plus interest); the "
                            "former officer may owe excise tax on Form 4720 (his liability, not FAOA's). Confirm with "
                            "CPA, including what (if anything) belongs on 40c and 40d.")}
    else:
        s["40b"] = {"answer": "", "cpa": "", "why": "No former-officer repayment in the data — answer from your records."}
    scc = usable[has_label(usable, LABEL_VA_SCC)]
    if len(scc):
        s["41"] = {"answer": "VA", "cpa": "Yes",
                   "why": (f"Virginia SCC filing fees ({fmt_money(int(scc['_report_cents'].sum()))}) show FAOA is "
                           "registered in Virginia. The SCC fee is the corporate filing; a copy of the return is "
                           "usually required only where FAOA is registered to solicit contributions (in Virginia, "
                           "with VDACS). Confirm whether Virginia requires a copy; otherwise enter \"None\".")}
    else:
        s["41"] = {"answer": "", "cpa": "", "why": "No state filing fees in the data — list states that require a copy."}
    nec = nec_summary(usable, tax_year)
    over = nec[nec["Over $100,000 (Part VI line 51)"] == "Yes"]
    if over.empty:
        top = (f" Largest 1099-NEC payee: {nec.iloc[0]['Payee']} ({fmt_money(dollars_to_cents(nec.iloc[0]['Amount']))})."
               if not nec.empty else "")
        s["51"] = {"answer": "None", "cpa": "",
                   "why": f"No independent contractor was paid more than $100,000 (1099-NEC payee totals).{top}"}
    else:
        s["51"] = {"answer": "; ".join(f"{r['Payee']} ({fmt_money(dollars_to_cents(r['Amount']))})"
                                       for _, r in over.head(5).iterrows()), "cpa": "",
                   "why": "Contractors paid over $100,000 — give name, address, type of service and compensation."}
    s["52"] = {"answer": "Yes", "cpa": "", "why": "All 501(c)(3) organizations must complete and attach Schedule A."}
    return s


def resolve_answers(inputs: ReportInputs, suggestions: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    out = {}
    for line, _, _ in PART_V_VI_QUESTIONS:
        if line in inputs.answers and inputs.answers[line] is not None:
            out[line] = str(inputs.answers[line]).strip()
        else:
            out[line] = suggestions.get(line, {}).get("answer", "")
    return out


# =============================================================================
# INGEST NOTES (shown before the results)
# =============================================================================

def ingest_notes(files: List[LoadedFile], df: pd.DataFrame, cov: pd.DataFrame, dup_table: pd.DataFrame,
                 tax_year: int, dup_choices: Dict[Tuple[int, int], str], include_other_year: bool,
                 ignored_exclusions: List[str]) -> List[Note]:
    """File-level and coverage checks. Pure."""
    nb = NoteBook()
    rerun = "Re-run the statement through Tool 1 and upload it again."
    for f in files:
        if f.error:
            nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Ingest", f"File not used: {f.name}", detail=f.error,
                   fix="Export the file again from Tool 1 (it must have Year, Month, Date, Description, Amount).")
        if f.missing_columns:
            nb.add(GROUP_REVIEW, SEV_REVIEW, "Ingest", f"{f.name}: missing column(s) added as blanks",
                   detail=", ".join(f.missing_columns), fix=rerun)
        if f.encoding_note:
            nb.add(GROUP_REVIEW, SEV_REVIEW, "Ingest", f"{f.name}: encoding", detail=f.encoding_note)
    for ym, names in find_duplicate_months(files).items():
        kept = dup_choices.get(ym)
        if kept in names:
            nb.add(GROUP_INFO, SEV_INFO, "Ingest", f"Two files for statement period {ym[0]}-{ym[1]:02d}: kept {kept}",
                   count=len(names), where=f"{ym[0]}-{ym[1]:02d}",
                   detail="Not used: " + ", ".join(n for n in names if n != kept))
        else:
            nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Ingest", f"Two files for statement period {ym[0]}-{ym[1]:02d}",
                   count=len(names), where=f"{ym[0]}-{ym[1]:02d}", detail=", ".join(names),
                   fix="Choose which file to keep.")
    if df.empty:
        return nb.notes

    # Statement periods expected for the tax year (Year/Month columns)
    present = {(int(y), int(m)) for y, m, ok in zip(df["_year"], df["_month"], df["_ym_ok"]) if ok}
    missing = [m for m in range(1, 13) if (tax_year, m) not in present]
    if missing:
        nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Coverage",
               f"Statement periods missing for {tax_year}: {', '.join(f'{tax_year}-{m:02d}' for m in missing)}",
               count=len(missing), where=", ".join(f"{tax_year}-{m:02d}" for m in missing),
               fix="Run the missing statement(s) through Tool 1 and upload them.")
    other_periods = sorted({f"{y}-{m:02d}" for (y, m) in present if y != tax_year})
    if other_periods:
        nb.add(GROUP_INFO, SEV_INFO, "Coverage", "Files for statement periods outside the tax year",
               where=", ".join(other_periods),
               detail=(f"Rows are assigned to {tax_year} by Date, so a next-year statement (e.g. January "
                       f"{tax_year + 1}) is how late-December {tax_year} activity gets in. Its {tax_year + 1} rows "
                       "are excluded automatically."))

    # Files that mostly belong to another year
    for _, r in cov.iterrows():
        if r["Rows"] and r["Rows outside tax year"] / r["Rows"] > 0.5 and r["Rows outside tax year"] > 3:
            nb.add(GROUP_BLOCKERS if include_other_year else GROUP_REVIEW,
                   SEV_BLOCKER if include_other_year else SEV_REVIEW, "Coverage",
                   f"{r['File']}: most rows are dated outside {tax_year}",
                   count=int(r["Rows outside tax year"]), where=r["Statement period (Year/Month)"],
                   detail=f"Covers {fmt_date(r['First date'])} – {fmt_date(r['Last date'])}.",
                   fix="Confirm this file belongs to this tax year's upload.")

    # Gaps / overlaps between consecutive files (by Date)
    dated = cov[cov["First date"].notna() & cov["Last date"].notna()].reset_index(drop=True)
    quiet = []
    for k in range(1, len(dated)):
        prev, cur = dated.iloc[k - 1], dated.iloc[k]
        gap = (cur["First date"] - prev["Last date"]).days - 1
        if gap > GAP_BLOCKER_DAYS:
            nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Coverage",
                   f"Coverage gap: no transactions for {gap} days between files",
                   where=f"{prev['Statement period (Year/Month)']} → {cur['Statement period (Year/Month)']}",
                   detail=(f"{prev['File']} ends {fmt_date(prev['Last date'])}; {cur['File']} starts "
                           f"{fmt_date(cur['First date'])}."),
                   fix="Confirm no statement is missing (a quiet stretch with no activity is possible).")
        elif gap > GAP_REVIEW_DAYS:
            quiet.append(f"{fmt_date(prev['Last date'])} → {fmt_date(cur['First date'])} ({gap} days)")
        elif cur["First date"] <= prev["Last date"]:
            nb.add(GROUP_INFO, SEV_INFO, "Coverage", "Date ranges of two files overlap",
                   where=f"{prev['Statement period (Year/Month)']} / {cur['Statement period (Year/Month)']}",
                   detail=(f"{prev['File']} runs to {fmt_date(prev['Last date'])}; {cur['File']} starts "
                           f"{fmt_date(cur['First date'])}. Fine if no transaction appears in both — see the "
                           "duplicate check."))
    if quiet:
        nb.add(GROUP_REVIEW, SEV_REVIEW, "Coverage",
               f"{len(quiet)} quiet stretch(es) of {GAP_REVIEW_DAYS + 1}–{GAP_BLOCKER_DAYS} days with no transactions "
               "between files", count=len(quiet), detail="; ".join(quiet) + ".",
               fix="Normal if the account was quiet; otherwise check the statement dates.")
    all_dates = [d for d in df["_date"] if isinstance(d, dt.date)]
    if all_dates:
        start, end = dt.date(tax_year, 1, 1), dt.date(tax_year, 12, 31)
        earliest, latest = min(all_dates), max(all_dates)
        if earliest > start + dt.timedelta(days=YEAR_EDGE_TOLERANCE_DAYS):
            nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Coverage", f"Start of {tax_year} may not be covered",
                   detail=f"Earliest transaction is {fmt_date(earliest)}.",
                   fix=f"Upload the statement that covers early January {tax_year}.")
        if latest < end - dt.timedelta(days=YEAR_EDGE_TOLERANCE_DAYS):
            nb.add(GROUP_BLOCKERS, SEV_BLOCKER, "Coverage", f"End of {tax_year} may not be covered",
                   detail=(f"Latest transaction is {fmt_date(latest)}. Statement cycles end mid-month, so late-"
                           f"December activity usually sits in the January {tax_year + 1} statement."),
                   fix=(f"Run the January {tax_year + 1} statement through Tool 1 and upload it; its {tax_year + 1} "
                        "rows are excluded automatically."))

    # Duplicate transactions across files
    for _, r in dup_table.iterrows():
        rows = df[df["_dup_group"] == r["Group"]]
        if r["Status"].startswith("UNRESOLVED"):
            extra = int(rows.loc[rows["_used"], "_cents"].abs().sum() - abs(dollars_to_cents(r["Amount"])))
            nb.add_rows(GROUP_BLOCKERS, SEV_BLOCKER, "Duplicates",
                        f"Same transaction in more than one file: {r['Date']} \"{str(r['Description'])[:50]}\" "
                        f"{fmt_money(dollars_to_cents(r['Amount']))}",
                        rows, amount=extra,
                        detail=f"Files: {r['Files']}. Counted {r['Status'].split('counted ')[-1]} — overstated by {fmt_money(extra)}.",
                        fix=("Exclude the extra copy (tick 'Exclude extra copies of cross-file duplicates' or exclude "
                             "the row with a reason), or re-export the statements so they don't overlap."))
        else:
            nb.add_rows(GROUP_REVIEW, SEV_REVIEW, "Duplicates",
                        f"Duplicate across files excluded: {r['Date']} \"{str(r['Description'])[:50]}\"",
                        rows[~rows["_used"]], detail=f"Files: {r['Files']}. Kept one copy.",
                        fix="Confirm this was a true duplicate (not two identical real transactions).")

    # Other-year rows
    oy = df[df["_amount_ok"] & df["_ym_ok"] & ~df["_in_year"]]
    if len(oy):
        if include_other_year:
            nb.add_rows(GROUP_BLOCKERS, SEV_BLOCKER, "Tax year", f"Rows dated outside {tax_year} are being counted", oy,
                        fix=f"Turn off 'Include rows dated outside {tax_year}' unless your CPA says otherwise.")
        else:
            nb.add_rows(GROUP_REVIEW, SEV_REVIEW, "Tax year", f"Rows dated outside {tax_year} excluded", oy,
                        fix=f"Nothing to do here; make sure they are on the {tax_year - 1} or {tax_year + 1} return.")
    nodate = df[df["_amount_ok"] & df["_ym_ok"] & ~df["_date_ok"]]
    nb.add_rows(GROUP_REVIEW, SEV_REVIEW, "Data", "Unparseable Date — tax year taken from the file's Year", nodate,
                fix="Fix the date in Tool 1 and re-export.")
    nb.add_rows(GROUP_BLOCKERS, SEV_BLOCKER, "Data", "Unparseable Amount (row not counted)",
                df[~df["_amount_ok"]], amount=0, fix="Fix the amount in Tool 1 and re-export.")
    nb.add_rows(GROUP_BLOCKERS, SEV_BLOCKER, "Data", "Unparseable Year/Month (row not counted)",
                df[df["_amount_ok"] & ~df["_ym_ok"]], fix="Fix Year/Month in Tool 1 and re-export.")
    if ignored_exclusions:
        rows = df[df["Row ID"].isin(ignored_exclusions)]
        nb.add_rows(GROUP_BLOCKERS, SEV_BLOCKER, "Exclusions", "Exclusion ticked without a reason — not applied", rows,
                    fix="Enter a reason for each excluded row (or untick it).")
    return nb.notes


# =============================================================================
# THE REPORT
# =============================================================================

def build_report(df: pd.DataFrame, inputs: ReportInputs, tax_year: int,
                 pre_notes: Optional[List[Note]] = None, coverage: Optional[pd.DataFrame] = None,
                 duplicates: Optional[pd.DataFrame] = None) -> AnnualReport:
    """Build every number, schedule and note from scoped transactions + manual inputs. Pure."""
    nb = NoteBook(pre_notes)
    df = df.copy()
    usable = df[df["_used"]]
    G_B, G_R, G_C, G_A, G_D, G_E, G_I = (GROUP_BLOCKERS, GROUP_REVIEW, GROUP_CPA, GROUP_ATTACH, GROUP_DEADLINES,
                                         GROUP_ELIGIBILITY, GROUP_INFO)
    retag = "Re-run statement period {p} in Tool 1 and tag the row(s), then upload again."

    def fix_for(rows: pd.DataFrame, what: str) -> str:
        return retag.format(p=where_str(rows) or "?").replace("tag the row(s)", what)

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
            nb.add(G_B, SEV_BLOCKER, "Part I", f"Ticket split for '{r['Label']}' exceeds its line 6b income",
                   s - r["Line 6b gross (cents)"], 1, fix="Lower the contribution portion.")
        if s < 0:
            nb.add(G_B, SEV_BLOCKER, "Part I", f"Ticket split for '{r['Label']}' is negative", abs(s), 1,
                   fix="Enter a positive amount or 0.")
        if s == 0 and r["Line 6b gross (cents)"] > 0:
            nb.add(G_R, SEV_REVIEW, "Part I",
                   f"No contribution portion entered for '{r['Label']}'",
                   int(r["Line 6b gross (cents)"]), int(r["Rows"]),
                   detail=(f"Event Purpose notes: {r['Event Purpose notes'] or '(none)'}. Whatever attendees paid "
                           "above the value they received is a contribution and belongs on line 1."),
                   fix="Enter the contribution portion in the ticket-split input (0 if none).")
    for lbl in inputs.ticket_splits:
        if inputs.ticket_splits[lbl] and lbl not in set(events["Label"]):
            nb.add(G_B, SEV_BLOCKER, "Part I", f"Ticket split entered for '{lbl}', which has no line 6b income",
                   inputs.ticket_splits[lbl], 1, fix="Set it to 0.")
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

    entries = {k: tagged.get(k, 0) for k in EZ_REVENUE_LINES + EZ_EXPENSE_LINES}
    entries["1"] = tagged["1"] + split_total
    entries["6b"] = tagged["6b"] - split_total
    entries["5b"] = int(inputs.line_5b)
    entries["7b"] = int(inputs.line_7b)
    entries["19"] = int(inputs.line_19_override) if inputs.line_19_override is not None else p2c["27"][0]
    entries["20"] = tagged[EZ_OTHER_CHANGES_LINE] + int(inputs.line_20_adjustment)
    p1c = compute_part_i(entries)

    entries_d = {k: round_to_dollar(entries[k]) for k in EZ_ENTRY_LINES}
    if inputs.line_19_override is None:
        entries_d["19"] = p2d["27"][0]
    p1d = compute_part_i(entries_d)
    paren_d = round_to_dollar(paren_cents)

    recon = {"diff_cents": p2c["27"][1] - p1c["21"], "diff_dollars": p2d["27"][1] - p1d["21"],
             "line21_dollars": p1d["21"], "line27b_dollars": p2d["27"][1]}

    # ---------------- Label-based amounts used in notes ----------------
    def amt(mask) -> int:
        return int(usable.loc[mask, "_report_cents"].sum())

    cos_mask = has_label(usable, LABEL_CHIEF_OF_STAFF)
    ynj_mask = has_label(usable, LABEL_YOUR_NEXT_JUMP)
    shine_mask = has_label(usable, LABEL_SHINE_GRANT)
    repay_mask = usable["_on_line20"] & has_label(usable, LABEL_LINE20_REPAYMENT)
    ads_mask = has_label(usable, LABEL_JOURNAL_ADS) & ~usable["_expense_type"]
    int_mask = has_label(usable, LABEL_INTEREST)
    scc_mask = has_label(usable, LABEL_VA_SCC)
    gala_spons_mask = has_label(usable, LABEL_GALA_SPONSORSHIP)
    cos_c, ynj_c = amt(cos_mask & (usable["_ez"] == "13")), amt(ynj_mask & (usable["_ez"] == "13"))
    shine_c, repay_c, ads_c = amt(shine_mask & (usable["_ez"] == "10")), amt(repay_mask), amt(ads_mask)
    int_c, scc_c = amt(int_mask & (usable["_ez"] == "4")), amt(scc_mask)
    l16_unlabeled = usable[(usable["_ez"] == "16") & (usable["_label990"] == "")]
    l8_unlabeled = usable[(usable["_ez"] == "8") & (usable["_label990"] == "")]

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

    def program_note(name: str) -> str:
        return " ".join(v for k, v in PROGRAM_NOTES.items() if k.lower() in str(name).lower())

    # ---------------- Grants / Schedule O ----------------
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
                        "Statement periods": r["Statement periods"]})
    sched_o_grantees_over = pd.DataFrame(go_rows, columns=["Recipient", "Recipient type", "Class of activity", "Amount",
                                                           "Address (organizations)",
                                                           "Relationship to FAOA insider (individuals)",
                                                           "Statement periods"])
    sched_o_line10 = grants.assign(Amount=grants["Amount (cents)"].map(_c2d)).drop(columns=["Amount (cents)"])

    def by_label(code):
        sub = usable[usable["_ez"] == code].copy()
        sub["_l"] = sub["_label990"].where(sub["_label990"] != "", "(no description — label needed)")
        out = [{"Description (Itemization Label (990))": l, "Rows": len(g), "Amount": _c2d(g["_report_cents"].sum())}
               for l, g in sub.groupby("_l")]
        t = pd.DataFrame(out, columns=["Description (Itemization Label (990))", "Rows", "Amount"])
        return t.sort_values("Amount", ascending=False).reset_index(drop=True)

    sched_o_line8 = by_label("8")
    sched_o_line16 = by_label("16")

    l20_rows = usable[usable["_on_line20"]]
    l20 = []
    draft_used = []
    for _, r in l20_rows.iterrows():
        expl = str(r["Event Purpose"]).strip()
        if not expl:
            expl = LINE20_DRAFT_EXPLANATION
            draft_used.append(r["Row ID"])
        l20.append({"Date": r["Date"], "Description": r["Description"], "Label": r["_label_any"],
                    "Amount": _c2d(r["_report_cents"]), "Schedule O explanation": expl,
                    "Explanation source": "DRAFT — complete it" if not str(r["Event Purpose"]).strip()
                    else "Treasurer (Event Purpose)", "Row ID": r["Row ID"]})
    if inputs.line_20_adjustment:
        l20.append({"Date": "", "Description": "Manual adjustment", "Label": "",
                    "Amount": _c2d(inputs.line_20_adjustment),
                    "Schedule O explanation": inputs.line_20_adjustment_explanation,
                    "Explanation source": "Manual input", "Row ID": ""})
    sched_o_line20 = pd.DataFrame(l20, columns=["Date", "Description", "Label", "Amount", "Schedule O explanation",
                                                "Explanation source", "Row ID"])
    line20_text = " ".join(sorted({x for x in sched_o_line20["Schedule O explanation"] if str(x).strip()}))

    sched_o_text = {
        "Part I, line 20 (other changes in net assets)": line20_text,
        "Part II, line 24 (other assets)": inputs.line_24_description,
        "Part II, line 26 (total liabilities)": inputs.line_26_description,
        "Part III, line 31 (other program services)": inputs.program_descriptions.get("__other__", ""),
    }

    # ---------------- Schedule B ----------------
    line1_rows = usable[usable["_ez"] == "1"]
    sb = []
    for sponsor, g in line1_rows[line1_rows["Sponsor Name"].str.strip() != ""].groupby("Sponsor Name"):
        sb.append({"Contributor (Sponsor Name)": sponsor, "Rows": len(g), "Amount (cents)": int(g["_report_cents"].sum()),
                   "Statement periods": _periods_str(g["_period"])})
    sched_b = pd.DataFrame(sb, columns=["Contributor (Sponsor Name)", "Rows", "Amount (cents)", "Statement periods"])
    special_c = max(SCHEDULE_B_GENERAL_THRESHOLD * 100,
                    int((Decimal(p1c["1"]) * SCHEDULE_B_SPECIAL_RULE_PCT).quantize(Decimal("1"), ROUND_HALF_UP)))
    sched_b = sched_b.sort_values("Amount (cents)", ascending=False).reset_index(drop=True)
    sched_b["Amount"] = sched_b["Amount (cents)"].map(_c2d)
    sched_b["≥ $5,000 (general rule)"] = sched_b["Amount (cents)"].map(
        lambda c: "Yes" if c >= SCHEDULE_B_GENERAL_THRESHOLD * 100 else "")
    sched_b["≥ special-rule threshold"] = sched_b["Amount (cents)"].map(lambda c: "Yes" if c >= special_c else "")
    n_b = int((sched_b["Amount (cents)"] >= SCHEDULE_B_GENERAL_THRESHOLD * 100).sum())
    sched_b = sched_b.drop(columns="Amount (cents)")
    sched_b_thresholds = {"general_cents": SCHEDULE_B_GENERAL_THRESHOLD * 100, "special_cents": special_c,
                          "line1_cents": p1c["1"]}

    # ---------------- Schedule G / A / L / eligibility ----------------
    g_events = p1c["6b"] + paren_cents
    sched_g = pd.DataFrame([
        {"Test": "Line 6b gross income + contributions from events (6b parenthetical)",
         "Amount": _c2d(g_events), "Threshold": f"more than ${SCHEDULE_G_THRESHOLD:,}",
         "Schedule G required?": "Yes — Part II (fundraising events)" if g_events > SCHEDULE_G_THRESHOLD * 100 else "No"},
        {"Test": "Line 6a gaming gross income", "Amount": _c2d(p1c["6a"]),
         "Threshold": f"more than ${SCHEDULE_G_THRESHOLD:,}",
         "Schedule G required?": "Yes — Part III (gaming)" if p1c["6a"] > SCHEDULE_G_THRESHOLD * 100 else "No"},
    ])
    sched_a = pd.DataFrame([
        {"Item": "Line 1 — Contributions, gifts, grants", "Amount (cents)": _c2d(p1c["1"]), "Whole dollars": p1d["1"]},
        {"Item": "Line 2 — Program service revenue", "Amount (cents)": _c2d(p1c["2"]), "Whole dollars": p1d["2"]},
        {"Item": "Line 3 — Membership dues", "Amount (cents)": _c2d(p1c["3"]), "Whole dollars": p1d["3"]},
        {"Item": "Line 4 — Investment income", "Amount (cents)": _c2d(p1c["4"]), "Whole dollars": p1d["4"]},
        {"Item": "Gross receipts (Item L) — excludes line 20", "Amount (cents)": _c2d(p1c["L"]), "Whole dollars": p1d["L"]},
    ])
    sched_l = pd.DataFrame([{"Date": r["Date"], "Description": r["Description"],
                             "Amount repaid": _c2d(r["_report_cents"]),
                             "Disqualified person": "Former officer (name per board records)",
                             "Notes": "Schedule L, Part I: describe the transaction; repayment = correction (CPA to "
                                      "confirm amount plus interest and whether corrected)."}
                            for _, r in usable[repay_mask].iterrows()],
                           columns=["Date", "Description", "Amount repaid", "Disqualified person", "Notes"])
    ubi = {"journal_ads_cents": ads_c, "threshold_cents": UBI_GROSS_THRESHOLD * 100,
           "lines": ", ".join(sorted(set(usable.loc[ads_mask, "_ez"]) - {""}))}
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

    # ---------------- 1099-NEC ----------------
    thr_c, thr_note = nec_threshold_cents(tax_year)
    nec_df = nec_summary(usable, tax_year)
    due = nec_due_date(tax_year)
    nec_info = {"threshold": fmt_money(thr_c), "threshold_note": thr_note, "due_date": fmt_long_date(due),
                "reminders": (f"Have a Form W-9 on file for every payee and confirm names and entity types (an LLC "
                              f"taxed as a corporation generally doesn't get a 1099-NEC). {tax_year} Forms 1099-NEC are "
                              f"due to recipients and the IRS by {fmt_long_date(due)} (verify current year). Card and "
                              "PayPal payments are reported by the processor on Form 1099-K, so Tool 1 leaves their "
                              "payee blank and they are not in these totals.")}

    # ---------------- Part V/VI ----------------
    suggestions = suggest_answers(usable, tax_year)
    answers = resolve_answers(inputs, suggestions)

    # =====================================================================
    # NOTES TO THE TREASURER
    # =====================================================================
    nz = usable[usable["_cents"] != 0]

    # --- Blockers ---
    no_line = nz[(nz["_rev990"] == "") & (nz["_exp990"] == "") & (nz["_ez"] == "")]
    nb.add_rows(G_B, SEV_BLOCKER, "Part I", "Rows with no Form 990 or 990-EZ line — missing from Part I", no_line,
                fix=fix_for(no_line, "tag each row with its Form 990 line"))
    unrec = nz[~nz["_ez"].isin(EZ_DATA_LINES) & ~nz.index.isin(no_line.index)]
    nb.add_rows(G_B, SEV_BLOCKER, "Part I", "Form 990 / 990-EZ line code not recognized — missing from Part I", unrec,
                fix=fix_for(unrec, "re-tag the row(s)"))
    nfi = usable[usable["_nfi"]]
    nb.add_rows(G_B, SEV_BLOCKER, "Tagging", "Needs Further Investigation = TRUE", nfi,
                fix=fix_for(nfi, "resolve the investigation and clear the flag"))
    if not any(any(v) for v in p2_in.values()):
        nb.add(G_B, SEV_BLOCKER, "Part II", "Part II balances not entered",
               detail="Line 22 needs each bank account's balance at the beginning and end of the year.",
               fix="Enter the January 1 and December 31 balances from the bank statements.")
    if recon["diff_cents"] != 0:
        nb.add(G_B, SEV_BLOCKER, "Part II", "Part II line 27(B) does not equal Part I line 21",
               amount=abs(recon["diff_cents"]),
               detail=(f"Line 27(B) {fmt_money(p2c['27'][1])} vs line 21 {fmt_money(p1c['21'])} (difference "
                       f"{fmt_money(recon['diff_cents'])}). On a cash basis this usually means a missing statement, a "
                       "duplicate, an other-year row, or an internal transfer between FAOA accounts counted as an "
                       "expense."),
               fix="Check coverage and duplicates above, look for transfers on lines 16/8, and confirm the balances.")
    elif recon["diff_dollars"] != 0:
        nb.add(G_R, SEV_REVIEW, "Part II", "Whole-dollar rounding difference between line 27(B) and line 21",
               amount=abs(recon["diff_dollars"]) * 100,
               detail=(f"In cents they agree, but rounding each entry gives line 21 {fmt_whole(p1d['21'])} vs 27(B) "
                       f"{fmt_whole(p2d['27'][1])}. The form must agree exactly."),
               fix="Ask the CPA which entry to adjust by the rounding difference.")
    if inputs.prior_year_line_21 is not None and round_to_dollar(inputs.prior_year_line_21) != p1d["19"]:
        nb.add(G_B, SEV_BLOCKER, "Part I", "Line 19 does not agree with last year's line 21",
               amount=abs(p1c["19"] - inputs.prior_year_line_21),
               detail=f"Line 19 {fmt_whole(p1d['19'])} vs prior-year line 21 {fmt_whole(round_to_dollar(inputs.prior_year_line_21))}.",
               fix="Check the January 1 balances, or ask the CPA whether last year's return needs a line 20 entry.")
    if inputs.line_19_override is not None and p1d["19"] != p2d["27"][0]:
        nb.add(G_R, SEV_REVIEW, "Part II", "Line 19 was overridden and differs from Part II line 27(A)",
               amount=abs(p1c["19"] - p2c["27"][0]), fix="Make line 19 equal 27(A) unless the CPA says otherwise.")

    # --- Review ---
    nb.add_rows(G_R, SEV_REVIEW, "Schedule O", "Line 8 other revenue with no Itemization Label (990)", l8_unlabeled,
                fix=fix_for(l8_unlabeled, "give each row an Itemization Label (990)"))
    nb.add_rows(G_R, SEV_REVIEW, "Schedule O", "Line 16 other expenses with no Itemization Label (990)", l16_unlabeled,
                detail="Schedule O needs a description for every line 16 amount.",
                fix=fix_for(l16_unlabeled, "identify the payment and give it an Itemization Label (990) — or exclude "
                                           "it with a reason if it is an internal transfer"))
    transfers = usable[(usable["_on_rev_line"] | usable["_on_exp_line"])
                       & usable["Description"].str.lower().str.contains(TRANSFER_PATTERN, regex=True)]
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "Description mentions a transfer — counted as revenue/expense", transfers,
                detail="If the money moved between FAOA's own accounts it is not revenue or expense.",
                fix=fix_for(transfers, "mark internal transfers so they drop out") +
                " (Or exclude the row here with a reason.)")
    nospons = line1_rows[line1_rows["Sponsor Name"].str.strip() == ""]
    nb.add_rows(G_R, SEV_REVIEW, "Schedule B", "Contributions (line 1) with no Sponsor Name", nospons,
                fix=fix_for(nospons, "enter the contributor's name"))
    grant_rows = usable[usable["_ez"] == "10"]
    blank_rcpt = grant_rows[grant_rows["Grant Recipient"].str.strip() == ""]
    nb.add_rows(G_R, SEV_REVIEW, "Schedule O", "Grants (line 10) with no Grant Recipient", blank_rcpt,
                detail="Older-format files have no Grant Recipient column." if blank_rcpt["_older"].any() else "",
                fix=fix_for(blank_rcpt, "enter the recipient"))
    noprog = usable[usable["_program"] & (usable["Program Service (Part III)"].str.strip() == "")]
    nb.add_rows(G_R, SEV_REVIEW, "Part III", "Program expenses with no Program Service (Part III) — counted on line 31",
                noprog, fix=fix_for(noprog, "choose the program service"))
    nb.add_rows(G_R, SEV_REVIEW, "Part I", "Line 11 used (only for 501(c)(8)/(9)/(17) member benefits — not FAOA)",
                usable[usable["_ez"] == "11"], fix=fix_for(usable[usable["_ez"] == "11"], "re-tag to the right line"))
    qb = usable[(usable["_ez"] == "13") & label_contains(usable, [QUICKBOOKS_KEYWORD], include_description=True)]
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "QuickBooks is on line 13 (professional fees)", qb,
                detail="This month was probably exported before the Tool 1 fix. Tool 2 has not changed it.",
                fix=f"Re-run statement period {where_str(qb)} in the current Tool 1 so the subscription gets its "
                    "current line, then upload again.")
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "Tool 1's 990-EZ line was blank (current-format file) — derived from the Form 990 line",
                usable[usable["_ez_derived_current"]], fix="Re-run the month in Tool 1 to confirm.")
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "Tool 1's 990-EZ line differs from the Form 990 → 990-EZ mapping (Tool 1 value used)",
                usable[usable["_ez_mismatch"]], fix="Confirm the line in Tool 1.")
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "990-EZ line present but Form 990 line blank (Tool 1 value used)",
                nz[nz["_ez"].isin(EZ_REVENUE_LINES + EZ_EXPENSE_LINES) & (nz["_rev990"] == "") & (nz["_exp990"] == "")],
                fix="Confirm the line in Tool 1.")
    mism = nz[((nz["_cents"] > 0) & ((nz["_exp990"] != "") | nz["_on_exp_line"]))
              | ((nz["_cents"] < 0) & ((nz["_rev990"] != "") | nz["_on_rev_line"]))
              | ((nz["_rev990"] != "") & (nz["_exp990"] != ""))]
    nb.add_rows(G_R, SEV_REVIEW, "Tagging", "Deposit on an expense line or withdrawal on a revenue line (netted against its line)",
                mism, detail=("Usually a refund or chargeback. Tool 2 nets these against the line (so Part II "
                              "reconciles to cash) rather than adding absolute values."), fix="Confirm the line.")
    exp_rows = usable[usable["_expense_type"] & (usable["_cents"] != 0)]
    nb.add_rows(G_R, SEV_REVIEW, "Functional", "Expenses with blank Form 990 Functional Category",
                exp_rows[exp_rows["Form 990 Functional Category"] == ""],
                fix="Choose Program / M&G / Fundraising in Tool 1 (Program matters for Part III).")
    nb.add_rows(G_R, SEV_REVIEW, "Functional", "Expenses with an unrecognized functional category",
                exp_rows[(exp_rows["Form 990 Functional Category"] != "")
                         & ~exp_rows["Form 990 Functional Category"].isin(VALID_FUNCTIONAL_CATEGORIES)],
                fix="Use Program, M&G or Fundraising.")
    nb.add_rows(G_R, SEV_REVIEW, "Part III", "Program-category expense on line 6c (direct event expense)",
                usable[usable["_program"] & (usable["_ez"] == "6c")],
                detail="Counted in Part III but not in line 17.", fix="Confirm the functional category.")
    if p1c["5a"] and not inputs.line_5b:
        nb.add(G_R, SEV_REVIEW, "Part I", "Line 5a has sales of assets but line 5b (cost basis) is 0", p1c["5a"],
               fix="Enter the cost basis and sales expenses.")
    if p1c["7a"] and not inputs.line_7b:
        nb.add(G_R, SEV_REVIEW, "Part I", "Line 7a has inventory sales but line 7b (cost of goods sold) is 0", p1c["7a"],
               fix="Enter cost of goods sold.")
    for rid in draft_used:
        r = usable[usable["Row ID"] == rid]
        nb.add_rows(G_R, SEV_REVIEW, "Schedule O", "Line 20 explanation is a DRAFT (Event Purpose was blank)", r,
                    detail=f"Draft: \"{LINE20_DRAFT_EXPLANATION}\"",
                    fix="Complete the bracketed part, or record the explanation in Event Purpose in Tool 1.")
    if inputs.line_20_adjustment and not inputs.line_20_adjustment_explanation.strip():
        nb.add(G_R, SEV_REVIEW, "Schedule O", "Line 20 manual adjustment has no Schedule O explanation",
               abs(inputs.line_20_adjustment), fix="Explain the adjustment.")
    for line, txt, label in (("24", inputs.line_24_description, "other assets"),
                             ("26", inputs.line_26_description, "liabilities")):
        if (p2d[line][0] or p2d[line][1]) and not txt.strip():
            nb.add(G_R, SEV_REVIEW, "Schedule O", f"Part II line {line} ({label}) is not zero — describe in Schedule O",
                   max(abs(p2c[line][0]), abs(p2c[line][1])), fix="Enter the description.")
    if not inputs.primary_purpose.strip():
        nb.add(G_R, SEV_REVIEW, "Part III", "Primary exempt purpose not entered", fix="Enter it in Part III inputs.")
    for _, r in part3[part3["Line"].isin(PART_III_TOP_LINES + ["31"])].iterrows():
        if r["Expenses (cents)"] and not str(r["Description"]).strip():
            nb.add(G_R, SEV_REVIEW, "Part III", f"Line {r['Line']} description not entered ({r['Program service'] or 'other'})",
                   r["Expenses (cents)"], fix="Describe what was done and the number of persons benefited.")
    for _, r in sched_o_grantees_over.iterrows():
        if not r["Recipient type"]:
            nb.add(G_R, SEV_REVIEW, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — "
                   "enter recipient type", dollars_to_cents(r["Amount"]), 1, r["Statement periods"],
                   fix="Organization: give name and address. Individual: note any relationship to a FAOA insider.")
        elif r["Recipient type"] == "Organization" and not r["Address (organizations)"]:
            nb.add(G_R, SEV_REVIEW, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — address missing",
                   dollars_to_cents(r["Amount"]), 1, r["Statement periods"], fix="Enter the address.")
    cos_rows = usable[cos_mask]
    nb.add_rows(G_R, SEV_REVIEW, "1099-NEC", "Chief of Staff payments with no 1099-NEC Payee",
                cos_rows[cos_rows["1099-NEC Payee"].str.strip() == ""],
                detail=("Card/PayPal payments are reported on 1099-K and are correctly blank; anything else should "
                        "name the payee.") + (" Older-format files have no 1099-NEC Payee column."
                                              if cos_rows["_older"].any() else ""),
                fix="Confirm how each was paid; re-run in Tool 1 if the payee is missing.")
    if tax_year not in NEC_THRESHOLDS_BY_YEAR and tax_year > 2025:
        nb.add(G_R, SEV_REVIEW, "1099-NEC", "1099-NEC threshold for this year not in the app", detail=thr_note,
               fix="Update NEC_THRESHOLDS_BY_YEAR.")
    for _, r in nec_df[nec_df["Over $100,000 (Part VI line 51)"] == "Yes"].iterrows():
        nb.add(G_R, SEV_REVIEW, "Part VI line 51", f"Contractor paid over $100,000: {r['Payee']}",
               dollars_to_cents(r["Amount"]), r["Payments"], r["Statement periods"], fix="List on Part VI line 51.")
    officers = [o for o in inputs.officers if str(o.get("Name", "")).strip()]
    if not officers:
        nb.add(G_R, SEV_REVIEW, "Part IV", "Part IV officers and directors not entered",
               detail="Every officer, director, trustee and key employee is listed, even if unpaid (enter -0-).",
               fix="Fill in the Part IV table.")
    if any(CHIEF_OF_STAFF_NAME.split()[-1].lower() in str(o.get("Name", "")).lower() for o in officers):
        nb.add(G_R, SEV_REVIEW, "Part IV", f"{CHIEF_OF_STAFF_NAME} (Chief of Staff) is listed in Part IV",
               detail="The board decided the role is a part-time contractor, not an officer or key employee.",
               fix="Remove her from Part IV unless the board's decision changed.")
    unanswered = [ln for ln, _, kind in PART_V_VI_QUESTIONS
                  if kind == "yn" and not answers.get(ln)
                  and not (ln in CONDITIONAL_QUESTIONS and answers.get(CONDITIONAL_QUESTIONS[ln]) != "Yes")]
    if unanswered:
        nb.add(G_R, SEV_REVIEW, "Parts V–VI", f"{len(unanswered)} Yes/No question(s) not answered",
               count=len(unanswered), detail="Lines " + ", ".join(unanswered) + ".",
               fix="Answer them in the Part V/VI inputs.")
    if answers.get("35a") == "Yes" and not answers.get("35b"):
        nb.add(G_R, SEV_REVIEW, "Parts V–VI", "Line 35b (Form 990-T filed?) not answered", fix="Answer 35b.")

    # Excluded rows (treasurer exclusions and duplicate copies) — always listed
    for etype_, title in ((EXCL_TREASURER, "Rows excluded by the treasurer"),):  # duplicate copies: see Ingest
        ex = df[df["_excl_type"] == etype_]
        for _, r in ex.iterrows():
            one = ex[ex["Row ID"] == r["Row ID"]]
            nb.add_rows(G_R, SEV_REVIEW, "Exclusions", f"{title}: {r['Exclusion Reason']}", one,
                        fix="Preferred fix: re-run the statement in Tool 1 so the row is tagged correctly.")
    older = usable[usable["_older"]]
    for f_, g in older.groupby("Source File"):
        nb.add_rows(G_R, SEV_REVIEW, "Older format", f"Older-format file: {f_}", g, amount=0,
                    detail=("Form 1023 columns dropped; 990-EZ lines derived from the Form 990 lines; no Grant "
                            "Recipient, 1099-NEC Payee or Program Service columns (program inferred from labels)."),
                    fix=f"Re-run statement period {where_str(g)} through the current Tool 1 and upload it again.",
                    examples=0)

    # --- Discuss with CPA ---
    if len(usable[repay_mask]):
        nb.add_rows(G_C, SEV_CPA, "Part V line 40b", "Former-officer repayment — excess benefit transaction (40b, Schedule L Part I)",
                    usable[repay_mask], amount=repay_c, detail=suggestions["40b"]["why"],
                    fix="Ask the CPA to confirm 40b = Yes, prepare Schedule L Part I, and say what goes on 40c/40d.")
        nb.add_rows(G_C, SEV_CPA, "Part V line 38a", "Former-officer repayment is not treated as a loan (38a/38b = No/$0)",
                    usable[repay_mask], amount=repay_c, detail=suggestions["38a"]["why"],
                    fix="Confirm with the CPA.")
        nb.add_rows(G_C, SEV_CPA, "Part I line 20", "Former-officer repayment reported on line 20, not as revenue",
                    usable[repay_mask], amount=repay_c,
                    detail=("Excluded from revenue (line 9), gross receipts (Item L), Schedule A and Schedule B. "
                             "The CPA may also ask whether prior-year returns need amending."),
                    fix="Confirm line 20 treatment with the CPA.")
    if ads_c:
        nb.add_rows(G_C, SEV_CPA, "Part V line 35a", "Journal ads — possible unrelated business income",
                    usable[ads_mask], amount=ads_c,
                    detail=(f"Total {fmt_money(ads_c)} on line(s) {ubi['lines'] or '?'}. "
                            + ("$1,000 or more: 35a suggested Yes and Form 990-T may be required."
                               if ads_c >= UBI_GROSS_THRESHOLD * 100 else "Under the $1,000 line 35a threshold.")),
                    fix="Ask whether the ads are unrelated business income and whether a 990-T is needed.")
    if p1c["3"]:
        nb.add(G_C, SEV_CPA, "Part I line 3", "Membership dues on line 3 vs. line 1", p1c["3"],
               where=where_str(usable[usable["_ez"] == "3"]),
               detail="Dues that exceed the value of the benefits members receive are contributions (line 1).",
               fix="Ask the CPA whether any part of the dues belongs on line 1.")
    if not events.empty:
        nb.add(G_C, SEV_CPA, "Part I line 6b", "Fundraising-event ticket split", split_total,
               detail=(f"Contribution portion moved from 6b to line 1: {fmt_money(split_total)}. "
                       f"Per-event notes: " + " | ".join(f"{r['Label']}: {r['Event Purpose notes'] or '(none)'}"
                                                         for _, r in events.iterrows())),
               fix="Confirm the per-ticket value used for the split.")
    sw = usable[usable["_expense_type"] & label_contains(usable, SOFTWARE_KEYWORDS, include_description=True)]
    if len(sw):
        by = "; ".join(f"{lbl} ({', '.join(sorted(set(g['Form 990 Functional Category']) - {''})) or 'no category'}): "
                       f"{fmt_money(int(g['_report_cents'].sum()))}" for lbl, g in sw.groupby("_label_any"))
        nb.add_rows(G_C, SEV_CPA, "Functional", "Software subscriptions — Program or not?", sw,
                    amount=int(sw["_report_cents"].sum()), detail=f"By label: {by}.",
                    fix="Ask whether any subscription (e.g. the newsletter platform) should count as Program.", examples=0)
    if len(usable[scc_mask]):
        nb.add_rows(G_C, SEV_CPA, "Part V line 41", "States where a copy of the return is filed", usable[scc_mask],
                    amount=scc_c, detail=suggestions["41"]["why"], fix="Confirm whether Virginia requires a copy.",
                    examples=1)
    if not usable[usable["_sponsorship"]].empty:
        nb.add_rows(G_C, SEV_CPA, "Tagging", "Potential Sponsorship = TRUE — contribution or sponsorship?",
                    usable[usable["_sponsorship"]], fix="Confirm treatment (qualified sponsorship vs. advertising).")

    # --- Attach ---
    nb.add(G_A, SEV_REQUIRED, "Schedules", "Schedule A (Public Charity Status and Public Support)",
           detail="Always required for a 501(c)(3). Support figures for this year are on the Schedule A support table "
                  "(line 20 excluded); the CPA adds the prior four years.")
    o_reasons = []
    if p1d["8"]:
        o_reasons.append("line 8 other revenue")
    if p1d["10"]:
        o_reasons.append("line 10 grants")
    if p1d["16"]:
        o_reasons.append("line 16 other expenses")
    if p1d["20"]:
        o_reasons.append("line 20 other changes in net assets")
    if p2d["24"][0] or p2d["24"][1]:
        o_reasons.append("Part II line 24")
    if p2d["26"][0] or p2d["26"][1]:
        o_reasons.append("Part II line 26")
    if part3.loc[part3["Line"] == "31", "Expenses (cents)"].sum():
        o_reasons.append("Part III line 31")
    for ln in ("33", "34"):
        if answers.get(ln) == "Yes":
            o_reasons.append(f"line {ln} = Yes")
    if answers.get("35a") == "Yes" and answers.get("35b") == "No":
        o_reasons.append("line 35b = No")
    nb.add(G_A, SEV_REQUIRED if o_reasons else SEV_INFO, "Schedules", "Schedule O (Supplemental Information)",
           detail=("Needed for: " + ", ".join(o_reasons) + ".") if o_reasons else "No explanation triggered by the data.")
    if n_b:
        nb.add(G_A, SEV_REQUIRED, "Schedules", "Schedule B (Schedule of Contributors)",
               int(sched_b.loc[sched_b["≥ $5,000 (general rule)"] == "Yes", "Amount"].sum() * 100), n_b,
               detail=(f"{n_b} contributor(s) gave $5,000 or more. If FAOA uses the special rule (33⅓% support test) "
                       f"the threshold is the greater of $5,000 or 2% of line 1 = {fmt_money(special_c)}. Leave "
                       "Item H unchecked."))
    else:
        nb.add(G_A, SEV_INFO, "Schedules", "Schedule B not triggered",
               detail="No contributor reached $5,000 — check Item H (CPA to confirm).")
    if g_events > SCHEDULE_G_THRESHOLD * 100:
        nb.add(G_A, SEV_REQUIRED, "Schedules", "Schedule G, Part II (fundraising events)", g_events,
               detail="Line 6b gross income plus event contributions (6b parenthetical) exceed $15,000.")
    if p1c["6a"] > SCHEDULE_G_THRESHOLD * 100:
        nb.add(G_A, SEV_REQUIRED, "Schedules", "Schedule G, Part III (gaming)", p1c["6a"],
               detail="Gaming gross income exceeds $15,000.")
    for ln, form in ANSWER_ATTACHMENTS.items():
        if answers.get(ln) == "Yes":
            nb.add(G_A, SEV_REQUIRED, "Schedules", form, detail=f"Line {ln} answered Yes.")
    if answers.get("35a") == "Yes":
        nb.add(G_A, SEV_REQUIRED, "Schedules", "Form 990-T (separate return, if the CPA confirms UBI)",
               ads_c, detail="Line 35a = Yes. Form 990-T is filed separately, not attached.")

    # --- Deadlines ---
    nb.add(G_D, SEV_REQUIRED, "Deadlines", f"Forms 1099-NEC — due {fmt_long_date(due)}",
           detail=f"To recipients and the IRS. {thr_note} Verify current year.")
    rd, ed = return_due_date(tax_year), extended_due_date(tax_year)
    nb.add(G_D, SEV_REQUIRED, "Deadlines", f"Form 990-EZ — due {fmt_long_date(rd)}",
           detail=(f"15th day of the 5th month after year-end (May 15, {tax_year + 1}"
                   + (" falls on a weekend" if rd.day != 15 else "") + "). Must be filed electronically. Verify current year."))
    nb.add(G_D, SEV_INFO, "Deadlines", f"Form 8868 extension — 6 months, to {fmt_long_date(ed)}",
           detail=f"File Form 8868 by {fmt_long_date(rd)} to extend. Verify current year.")

    # --- Eligibility ---
    if p1d["L"] >= GROSS_RECEIPTS_FORM990_LIMIT:
        nb.add(G_E, SEV_BLOCKER, "Eligibility", "Gross receipts are $200,000 or more — must file Form 990", p1c["L"])
    else:
        nb.add(G_E, SEV_OK, "Eligibility", f"Gross receipts {fmt_whole(p1d['L'])} — under $200,000", p1c["L"])
    if p2d["25"][1] >= TOTAL_ASSETS_FORM990_LIMIT:
        nb.add(G_E, SEV_BLOCKER, "Eligibility", "Total assets are $500,000 or more — must file Form 990", p2c["25"][1])
    else:
        nb.add(G_E, SEV_OK, "Eligibility", f"Total assets {fmt_whole(p2d['25'][1])} — under $500,000", p2c["25"][1])
    if p1d["L"] <= GROSS_RECEIPTS_990N_LIMIT:
        nb.add(G_E, SEV_INFO, "Eligibility", "Gross receipts are $50,000 or less — Form 990-N may be an option",
               p1c["L"], detail="Depends on the 3-year average of gross receipts (information only; CPA to confirm).")

    # --- Information ---
    for _, r in nec_df.iterrows():
        if r["At/above threshold"].startswith("Yes"):
            nb.add(G_I, SEV_INFO, "1099-NEC", f"1099-NEC required: {r['Payee']}", dollars_to_cents(r["Amount"]),
                   r["Payments"], r["Statement periods"], detail="Confirm name and entity type against the W-9.")
    ynj_card = usable[ynj_mask & (usable["1099-NEC Payee"].str.strip() == "")]
    nb.add_rows(G_I, SEV_INFO, "1099-NEC", "Your Next Jump payments with no 1099-NEC payee (card/PayPal — 1099-K)",
                ynj_card, detail="Not counted toward the 1099-NEC total.")
    if len(cos_rows):
        mon = [(d.month if isinstance(d, dt.date) else int(m)) for d, m in zip(cos_rows["_date"], cos_rows["_month"])]
        first = min(mon)
        dated_used = [d.month for d in usable["_date"] if isinstance(d, dt.date) and d.year == tax_year]
        last = max(dated_used) if dated_used else 12
        missing_m = [m for m in range(first, last + 1) if m not in set(mon)]
        if missing_m:
            nb.add(G_I, SEV_INFO, "1099-NEC", "Months with no Chief of Staff payment",
                   count=len(missing_m), where=_months_str(missing_m),
                   detail=(f"Counting from her first payment ({MONTH_ABBR[first]}) to the last month with data "
                           f"({MONTH_ABBR[last]}), by payment date."))
    for _, r in sched_o_grantees_over.iterrows():
        nb.add(G_I, SEV_INFO, "Schedule O", f"Grantee over ${GRANT_LISTING_THRESHOLD:,}: {r['Recipient']} — list in Schedule O",
               dollars_to_cents(r["Amount"]), 1, r["Statement periods"])
    for _, r in sched_b[sched_b["≥ $5,000 (general rule)"] == "Yes"].iterrows():
        nb.add(G_I, SEV_INFO, "Schedule B", f"Contributor of $5,000 or more: {r['Contributor (Sponsor Name)']}",
               dollars_to_cents(r["Amount"]), r["Rows"], r["Statement periods"])
    if split_total:
        nb.add(G_I, SEV_INFO, "Schedule B", "Ticket-split contributions are not attributed to a contributor", split_total,
               detail="Confirm no single attendee's contribution portion reaches the Schedule B threshold.")
    if p1c["6d"] < 0:
        nb.add(G_I, SEV_INFO, "Part I", "Line 6d is a net loss (allowed; shown in parentheses on the form)", p1c["6d"])
    nb.add_rows(G_I, SEV_INFO, "Older format", "Older-format grants: blank expense line set to Form 990 line 2 (→ line 10)",
                usable[usable["_older_grant_fix"]])
    nb.add_rows(G_I, SEV_INFO, "Older format", "Older-format Program expenses: Program Service inferred from labels",
                usable[usable["_ps_inferred"]])
    nb.add(G_I, SEV_INFO, "Form", f"Line wording is from the {FORM_REVISION_USED}; compare with the {tax_year} form")

    notes = sorted(nb.notes, key=lambda c: (GROUP_ORDER.index(c.group) if c.group in GROUP_ORDER else 99,
                                            SEVERITY_ORDER.get(c.severity, 9)))

    # =====================================================================
    # TRANSCRIPTION SHEET
    # =====================================================================
    line_notes = {
        "1": " ".join(x for x in [
            "Contributions." if p1c["1"] else "",
            f"Includes {fmt_money(amt(gala_spons_mask & (usable['_ez'] == '1')))} gala sponsorship (Form 990 line 1c)."
            if gala_spons_mask.any() else "",
            f"Includes {fmt_money(split_total)} ticket-split contributions moved from 6b." if split_total else "",
            f"Schedule B: {n_b} contributor(s) at $5,000+." if n_b else ""] if x),
        "3": "Membership dues. CPA: dues exceeding the value of member benefits are contributions (line 1)." if p1c["3"] else "",
        "4": (f"Bank interest and Navy Federal savings dividends ({fmt_money(int_c)} labeled '{LABEL_INTEREST}')."
              if int_c else ""),
        "5b": "Not in bank data — manual input (default 0).",
        "6b": (f"Tickets/registrations, less {fmt_money(split_total)} ticket split. Write {fmt_whole(paren_d)} in the "
               f"\"not including $___\" blank." if p1c["6b"] or paren_d else ""),
        "6c": "Direct event costs (event marketing is on line 16). Not part of line 17." if p1c["6c"] else "",
        "6d": "Computed: 6a + 6b − 6c (may be negative).",
        "7b": "Not in bank data — manual input (default 0).",
        "8": " ".join(x for x in ["Describe in Schedule O (see Schedule O support)." if p1c["8"] else "",
                                  f"Journal ads {fmt_money(ads_c)} — see line 35a." if ads_c else "",
                                  f"{len(l8_unlabeled)} unlabeled item(s)." if len(l8_unlabeled) else ""] if x),
        "9": "Computed: 1 + 2 + 3 + 4 + 5c + 6d + 7c + 8." + (f" Excludes the {fmt_money(tagged['20'])} on line 20."
                                                      if tagged["20"] else ""),
        "10": " ".join(x for x in ["List in Schedule O." if p1c["10"] else "",
                                   f"FAO Shine spouse grants {fmt_money(shine_c)}." if shine_c else "",
                                   f"{len(sched_o_grantees_over)} grantee(s) over $5,000." if len(sched_o_grantees_over) else ""]
                       if x),
        "11": "Should be 0 for FAOA." if not p1c["11"] else "NOT expected for FAOA — see Review items.",
        "13": " ".join(x for x in [
            f"Chief of Staff contractor ({CHIEF_OF_STAFF_NAME}) {fmt_money(cos_c)} — not an officer; not in Part IV."
            if cos_c else "",
            f"Your Next Jump (FAO Bridge Program) {fmt_money(ynj_c)}." if ynj_c else ""] if x),
        "16": " ".join(x for x in [
            "Describe in Schedule O (by label)." if p1c["16"] else "",
            f"Virginia SCC filing fees {fmt_money(scc_c)}." if scc_c else "",
            f"{len(l16_unlabeled)} UNLABELED item(s) {fmt_money(int(l16_unlabeled['_report_cents'].sum()))} — identify."
            if len(l16_unlabeled) else ""] if x),
        "17": "Computed: lines 10 through 16 (6c is not included).",
        "18": "Computed: 9 − 17.",
        "19": ("Default: Part II line 27(A). Must equal last year's line 21." if inputs.line_19_override is None
               else "Manual override — differs from the default (Part II line 27(A))."),
        "20": " ".join(x for x in [
            "Explain in Schedule O." if p1c["20"] else "",
            f"Former-officer repayment {fmt_money(repay_c)} — not revenue; see 40b." if repay_c else "",
            f"Manual adjustment {fmt_money(inputs.line_20_adjustment)}." if inputs.line_20_adjustment else ""] if x),
        "21": (f"Computed: 18 + 19 + 20. Must equal Part II 27(B) ({fmt_whole(p2d['27'][1])})"
               + (": AGREES." if recon["diff_dollars"] == 0 else f": DIFFERENCE {fmt_whole(recon['diff_dollars'])}.")),
        "L": (f"Computed: 9 + 5b + 6c + 7b. "
              + ("Under $200,000 — OK for 990-EZ." if p1d["L"] < GROSS_RECEIPTS_FORM990_LIMIT
                 else "$200,000 or more — file Form 990.")
              + (" Line 20 excluded." if tagged["20"] else "")),
    }
    tr: List[Dict] = []

    def head(title):
        tr.append({"Line": "", "Form wording": title, "Amount or answer": "", "Treasurer note": ""})

    def row(line, wording, value, note=""):
        tr.append({"Line": line, "Form wording": wording, "Amount or answer": value, "Treasurer note": note})

    head("Heading items")
    row("G", HEADING_LABELS["G"], ORG_ACCOUNTING_METHOD, "")
    row("H", HEADING_LABELS["H"], "Leave unchecked" if n_b else "Check the box",
        f"Schedule B required ({n_b} contributor(s) of $5,000+)." if n_b
        else "No contributor reached $5,000 — CPA to confirm.")
    row("J", HEADING_LABELS["J"], ORG_EXEMPT_STATUS, "")
    row("L", HEADING_LABELS["L"], p1d["L"], line_notes["L"])
    head(PART_I_TITLE)
    for code in [c for c in PART_I_ORDER if c != "L"]:
        if code == "6a":
            row("6", EZ_LINE_LABELS["6"], "", "")
        desc = EZ_LINE_LABELS[code].replace("{paren}", f"{paren_d:,}")
        row(code, desc, p1d[code], line_notes.get(code, ""))
        if code == "6b":
            row("6b ( )", LINE_6B_PAREN_LABEL, paren_d,
                "Form 990 line 1c event contributions + ticket split; also included in line 1.")
    head(PART_II_TITLE)
    acct_note = "; ".join(f"{a.get('Account', '')}: {fmt_money(a.get('boy', 0))} → {fmt_money(a.get('eoy', 0))}"
                          for a in inputs.bank_accounts if a.get("Account") or a.get("boy") or a.get("eoy"))
    for k in PART_II_ORDER:
        for col, idx in (("(A) Beginning of year", 0), ("(B) End of year", 1)):
            note = ""
            if k == "22" and idx == 0:
                note = f"Accounts (beginning → end): {acct_note}" if acct_note else "Enter account balances."
            if k == "27" and idx == 1:
                note = ("Agrees with line 21." if recon["diff_dollars"] == 0
                        else f"DOES NOT agree with line 21 — difference {fmt_whole(recon['diff_dollars'])}.")
            if k == "27" and idx == 0:
                note = "Carried to line 19."
            if k in ("24", "26") and p2d[k][idx]:
                note = "Describe in Schedule O."
            row(f"{k} {col[:3]}", f"{PART_II_LABELS[k]} — {col}", p2d[k][idx], note)
    head(PART_III_TITLE)
    row("III", PART_III_PURPOSE_LABEL, inputs.primary_purpose or "(enter)", "")
    for _, r in part3.iterrows():
        if r["Line"] == "32":
            row("32", PART_III_LINE_LABELS["32"], int(r["Expenses ($)"]), "")
            continue
        desc = r["Description"] or "(enter description: what was done, number of persons benefited)"
        nm = r["Program service"]
        wording = f"{nm}: {desc}" if nm else "(no program)"
        note = " ".join(x for x in [
            f"Grants {fmt_whole(int(r['Grants ($)']))} — enter in '(Grants $___)'." if r["Grants ($)"] else "",
            f"Foreign grants box: {'CHECK' if r['Foreign grants'] == 'Yes' else 'leave unchecked'}." if nm else "",
            program_note(nm) if r["Line"] != "31" else "Describe in Schedule O. " + " ".join(
                program_note(x) for x in other_names)] if x).strip()
        row(f"{r['Line']}a" if nm else r["Line"], wording, int(r["Expenses ($)"]), note)
    head(PART_IV_TITLE)
    if officers:
        for o in officers:
            row("IV", f"{o.get('Name', '')}, {o.get('Title', '')}",
                round_to_dollar(dollars_to_cents(o.get("Compensation", 0))),
                f"(b) {o.get('Hours', '') or '?'} hrs/wk; (c) shown; (d) "
                f"{fmt_whole(round_to_dollar(dollars_to_cents(o.get('Benefits', 0))))}; (e) "
                f"{fmt_whole(round_to_dollar(dollars_to_cents(o.get('Other', 0))))}.")
    else:
        row("IV", "List each officer, director, trustee and key employee", "(enter)", "")
    row("IV", "Not listed: Chief of Staff", "—",
        f"{CHIEF_OF_STAFF_NAME} is a part-time 1099 contractor, not an officer or key employee (board decision); "
        f"her pay ({fmt_money(cos_c)}) is on line 13 and in the 1099-NEC summary.")
    head(PART_V_TITLE)
    for ln, wording, kind in PART_V_VI_QUESTIONS:
        if ln == PART_VI_FIRST_LINE:
            head(PART_VI_TITLE)
        a = answers.get(ln, "")
        if kind == "amount" and a not in ("", None):
            try:
                a = int(Decimal(str(a).replace("$", "").replace(",", "")))
            except InvalidOperation:
                pass
        sg = suggestions.get(ln)
        note = ""
        if sg:
            note = f"Suggested: {sg['answer'] or '(none)'} — {sg['why']}" + (
                " Confirm with CPA." if sg["cpa"] and "confirm with cpa" not in sg["why"].lower() else "")
            if str(answers.get(ln, "")) != str(sg["answer"]):
                note = f"YOUR ANSWER DIFFERS FROM THE SUGGESTION. {note}"
        if ln in CONDITIONAL_QUESTIONS and answers.get(CONDITIONAL_QUESTIONS[ln]) != "Yes" and not note:
            note = f"Only if {CONDITIONAL_QUESTIONS[ln]} is Yes."
        if ln in ANSWER_ATTACHMENTS and answers.get(ln) == "Yes":
            note = (note + f" Attach {ANSWER_ATTACHMENTS[ln]}.").strip()
        row(ln.replace("-", " §"), wording, a if a not in (None,) else "", note)
    transcription = pd.DataFrame(tr, columns=["Line", "Form wording", "Amount or answer", "Treasurer note"], dtype=object)

    # ---------------- Part I detail (cents) ----------------
    det = []
    for code in PART_I_ORDER:
        det.append({"Line": code, "Description": EZ_LINE_LABELS[code].replace("{paren}", "___"),
                    "Detail": "LINE TOTAL", "Rows": None, "Amount (cents)": _c2d(p1c[code]),
                    "Whole-dollar entry": p1d[code]})
        if code in EZ_DATA_LINES:
            sub = usable[usable["_ez"] == code]
            for lbl, g in sorted(sub.groupby("_label_any"), key=lambda kv: -abs(kv[1]["_report_cents"].sum())):
                det.append({"Line": code, "Description": "", "Detail": lbl, "Rows": len(g),
                            "Amount (cents)": _c2d(g["_report_cents"].sum()), "Whole-dollar entry": None})
            if code in ("1", "6b"):
                for _, r in ticket_split_table.iterrows():
                    a_ = r["Contribution portion moved to line 1"]
                    if a_:
                        det.append({"Line": code, "Description": "",
                                    "Detail": f"Ticket split: {r['Label']} ({'to' if code == '1' else 'from'} line 1)",
                                    "Rows": None, "Amount (cents)": a_ if code == "1" else -a_,
                                    "Whole-dollar entry": None})
            if code == "20" and inputs.line_20_adjustment:
                det.append({"Line": code, "Description": "", "Detail": "Manual adjustment", "Rows": None,
                            "Amount (cents)": _c2d(inputs.line_20_adjustment), "Whole-dollar entry": None})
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

    # ---------------- Trend by statement period ----------------
    periods = sorted({p for p in usable["_period"] if p != "?"})
    trend_rows = []
    for code in EZ_DATA_LINES + ["(none)"]:
        sub = usable[usable["_ez"] == code] if code != "(none)" else usable[~usable["_ez"].isin(EZ_DATA_LINES)]
        if sub.empty and code in ("(none)", "20"):
            continue
        r_ = {"Line": code, "Description": EZ_SHORT_LABELS.get(code, "Not on any Part I line")}
        for p in periods:
            r_[p] = _c2d(sub.loc[sub["_period"] == p, "_report_cents"].sum())
        r_["Total"] = _c2d(sub["_report_cents"].sum())
        trend_rows.append(r_)
    net = {"Line": "Net", "Description": "Net bank activity counted (deposits − withdrawals)"}
    for p in periods:
        net[p] = _c2d(usable.loc[usable["_period"] == p, "_cents"].sum())
    net["Total"] = _c2d(usable["_cents"].sum())
    trend_rows.append(net)
    monthly_trend = pd.DataFrame(trend_rows, columns=["Line", "Description"] + periods + ["Total"])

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
        r_ = {"990-EZ line": code}
        for fc in fcats:
            r_[fc] = _c2d(sub.loc[sub["_fc"] == fc, "_report_cents"].sum())
        r_["Total"] = _c2d(sub["_report_cents"].sum())
        fbl.append(r_)
    functional_by_line = pd.DataFrame(fbl, columns=["990-EZ line"] + fcats + ["Total"])
    d990 = []
    for kind, col, codecol in (("Revenue", "Form 990 Revenue Line", "_rev990"),
                               ("Expense", "Form 990 Expense Line", "_exp990")):
        sub = usable[(usable[codecol] != "")]
        for line, g in sub.groupby(col):
            d990.append({"Type": kind, "Form 990 line": line, "Rows": len(g),
                         "990-EZ line(s)": ", ".join(sorted(set(g["_ez"]) - {""})),
                         "Amount": _c2d(g["_report_cents"].sum())})
    form990_line_detail = pd.DataFrame(d990, columns=["Type", "Form 990 line", "Rows", "990-EZ line(s)", "Amount"])

    excl = df[df["_excl_reason"] != ""]
    exclusions = pd.DataFrame([{"Type": r["_excl_type"], "Row ID": r["Row ID"], "Source File": r["Source File"],
                                "Date": r["Date"], "Description": r["Description"],
                                "Amount": _c2d(r["_cents"]) if r["_amount_ok"] else r["Amount"],
                                "990-EZ line": r["_ez"], "Reason": r["_excl_reason"]}
                               for _, r in excl.iterrows()],
                              columns=["Type", "Row ID", "Source File", "Date", "Description", "Amount", "990-EZ line",
                                       "Reason"])

    return AnnualReport(
        tax_year=tax_year, title=REPORT_TITLE_TEMPLATE.format(year=tax_year),
        part1_cents=p1c, part1_dollars=p1d, paren_6b_cents=paren_cents, paren_6b_dollars=paren_d,
        part2_cents=p2c, part2_dollars=p2d, reconciliation=recon, part3_lines=part3, part3_programs=progs,
        primary_purpose=inputs.primary_purpose, transcription=transcription, answers=answers, suggestions=suggestions,
        part1_detail=part1_detail, monthly_trend=monthly_trend, functional_totals=functional_totals,
        functional_by_line=functional_by_line, form990_line_detail=form990_line_detail,
        ticket_split_table=ticket_split_table, sched_o_line8=sched_o_line8, sched_o_line10=sched_o_line10,
        sched_o_grantees_over=sched_o_grantees_over, sched_o_line16=sched_o_line16, sched_o_line20=sched_o_line20,
        sched_o_text=sched_o_text, sched_b=sched_b, sched_b_thresholds=sched_b_thresholds, sched_g=sched_g,
        sched_a=sched_a, sched_l=sched_l, ubi=ubi, nec=nec_df, nec_info=nec_info, eligibility=eligibility,
        coverage=coverage if coverage is not None else file_coverage(df),
        duplicates=duplicates if duplicates is not None else pd.DataFrame(),
        exclusions=exclusions, notes=notes, transactions=df,
    )


def process_files(uploads: List[Tuple[str, bytes]], inputs: Optional[ReportInputs] = None,
                  tax_year: Optional[int] = None, include_other_year: bool = False,
                  exclusions: Optional[Dict[str, str]] = None, exclude_duplicate_copies: bool = False,
                  dup_choices: Optional[Dict[Tuple[int, int], str]] = None) -> AnnualReport:
    """Whole pipeline without the UI (used by tests). Pure."""
    names = unique_names([n for n, _ in uploads])
    files = [read_monthly_csv(b, n) for n, (_, b) in zip(names, uploads)]
    combined, unresolved = combine_files(files, dup_choices or {})
    if unresolved:
        raise ValueError(f"Unresolved duplicate statement periods: {unresolved}")
    df = prepare_transactions(combined)
    ty = tax_year or default_tax_year(df)
    df, dups, ignored = apply_scope(df, ty, include_other_year, exclusions, exclude_duplicate_copies)
    cov = file_coverage(df)
    pre = ingest_notes(files, df, cov, dups, ty, dup_choices or {}, include_other_year, ignored)
    return build_report(df, inputs or ReportInputs(), ty, pre, cov, dups)


# =============================================================================
# EXPORTS — text report, Excel workbook, CSV
# =============================================================================

def transactions_export(df: pd.DataFrame) -> pd.DataFrame:
    out = df[EXPORT_COLUMNS].copy()
    out["Amount"] = [(c / 100 if ok else raw) for c, ok, raw in zip(df["_cents"], df["_amount_ok"], df["Amount"])]
    out.insert(out.columns.get_loc("Form 990-EZ Line") + 1, "990-EZ Line Used", df["_ez"].values)
    out.insert(out.columns.get_loc("Date") + 1, "Tax Year (by Date)",
               [d.year if isinstance(d, dt.date) else "" for d in df["_date"]])
    return out


def notes_frame(notes: List[Note]) -> pd.DataFrame:
    return pd.DataFrame([{"Group": c.group, "Severity": c.severity, "Area": c.area, "What it is": c.title,
                          "Amount": _c2d(c.amount_cents) if c.amount_cents else None,
                          "Rows": c.count or None, "Statement periods": c.where, "Detail": c.detail, "Fix": c.fix}
                         for c in notes],
                        columns=["Group", "Severity", "Area", "What it is", "Amount", "Rows", "Statement periods",
                                 "Detail", "Fix"])


def note_detail_frame(rep: AnnualReport) -> pd.DataFrame:
    rows = []
    t = rep.transactions.set_index("Row ID", drop=False)
    for c in rep.notes:
        for rid in c.row_ids:
            if rid in t.index:
                r = t.loc[rid]
                if isinstance(r, pd.DataFrame):
                    r = r.iloc[0]
                rows.append({"Group": c.group, "Note": c.title, "Row ID": rid, "Source File": r["Source File"],
                             "Date": r["Date"], "Description": r["Description"],
                             "Amount": r["_cents"] / 100 if r["_amount_ok"] else r["Amount"],
                             "Itemization Label (990)": r["Itemization Label (990)"],
                             "Form 990-EZ Line": r["Form 990-EZ Line"]})
    return pd.DataFrame(rows, columns=["Group", "Note", "Row ID", "Source File", "Date", "Description", "Amount",
                                       "Itemization Label (990)", "Form 990-EZ Line"])


def transcription_display(rep: AnnualReport) -> pd.DataFrame:
    """Transcription sheet with whole-dollar amounts formatted as text (for screen and text report)."""
    t = rep.transcription.copy()

    def f(v, line):
        if isinstance(v, (int,)) and not isinstance(v, bool):
            return fmt_whole(v)
        return "" if v is None else str(v)
    t["Amount or answer"] = [f(v, ln) for v, ln in zip(t["Amount or answer"], t["Line"])]
    return t


def _text_table(df: pd.DataFrame, money_cols=(), whole_cols=(), max_width=60) -> List[str]:
    if df is None or df.empty:
        return ["  (none)"]
    shown = df.copy()
    for c in shown.columns:
        def _blank(v):
            return v is None or (isinstance(v, float) and pd.isna(v))
        if c in money_cols:
            shown[c] = shown[c].map(lambda v: "" if _blank(v) or isinstance(v, str) else fmt_money(dollars_to_cents(v)))
        elif c in whole_cols:
            shown[c] = shown[c].map(lambda v: "" if _blank(v) or isinstance(v, str) else fmt_whole(v))
        else:
            shown[c] = shown[c].map(lambda v: "" if _blank(v) else (fmt_date(v) if isinstance(v, dt.date) else str(v)))
        shown[c] = shown[c].map(lambda s: s if len(s) <= max_width else s[: max_width - 1] + "…")
    widths = {c: max(len(str(c)), *(len(v) for v in shown[c])) for c in shown.columns}
    right = set(money_cols) | set(whole_cols)

    def fmt_row(vals):
        return "  " + " | ".join((v.rjust(widths[c]) if c in right else v.ljust(widths[c]))
                                 for c, v in zip(shown.columns, vals))
    lines = [fmt_row([str(c) for c in shown.columns]), "  " + "-+-".join("-" * widths[c] for c in shown.columns)]
    lines += [fmt_row(list(r)) for r in shown.itertuples(index=False)]
    return lines


def _wrap(text: str, width: int = 100, indent: str = "      ") -> List[str]:
    import textwrap
    return textwrap.wrap(str(text), width=width, initial_indent=indent, subsequent_indent=indent) or [indent]


def build_text_report(rep: AnnualReport) -> str:
    L: List[str] = []
    bar = "=" * 100

    def section(t):
        L.extend(["", bar, t, bar])

    nb = sum(c.severity == SEV_BLOCKER for c in rep.notes)
    nr = sum(c.severity == SEV_REVIEW for c in rep.notes)
    L += [rep.title, ORG_NAME, f"Generated {dt.date.today().isoformat()} — cash basis, calendar year {rep.tax_year}",
          f"Line wording: {FORM_REVISION_USED}. Whole dollars; totals computed from rounded entries.",
          f"Notes: {nb} blocker(s), {nr} review item(s)."]

    section("1. INGEST — COVERAGE BY FILE (statement periods)")
    L += _text_table(rep.coverage, money_cols=["Deposits", "Withdrawals"], max_width=60)
    if rep.duplicates is not None and not rep.duplicates.empty:
        L.append("")
        L.append("  Transactions found in more than one file:")
        L += _text_table(rep.duplicates, money_cols=["Amount"], max_width=60)

    section("2. FORM 990-EZ TRANSCRIPTION SHEET (whole dollars)")
    t = transcription_display(rep)
    for _, r in t.iterrows():
        if not r["Line"]:
            L += ["", f"  --- {r['Form wording']} ---"]
            continue
        wording = r["Form wording"] if len(r["Form wording"]) <= 70 else r["Form wording"][:69] + "…"
        L.append(f"  {r['Line']:<10} {wording:<71} {r['Amount or answer']:>14}")
        if r["Treasurer note"]:
            L += _wrap("Note: " + r["Treasurer note"], 110, "             ")

    section("3. NOTES TO THE TREASURER")
    for g in GROUP_ORDER:
        items = [c for c in rep.notes if c.group == g]
        if not items:
            continue
        L += ["", g.upper()]
        for c in items:
            meta = ", ".join(x for x in [fmt_money(c.amount_cents) if c.amount_cents else "",
                                         f"{c.count} row(s)" if c.count else "", c.where] if x)
            L.append(f"  [{c.severity}] {c.title}" + (f"  ({meta})" if meta else ""))
            if c.detail:
                L += _wrap(c.detail, 110)
            if c.fix:
                L += _wrap("Fix: " + c.fix, 110)

    section("4. SUPPORTING DETAIL")
    L.append("PART I DETAIL (cents)")
    L += _text_table(rep.part1_detail[["Line", "Detail", "Rows", "Amount (cents)", "Whole-dollar entry"]],
                     money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"], max_width=70)
    L += ["", "TREND BY STATEMENT PERIOD (990-EZ line × period)"]
    L += _text_table(rep.monthly_trend.drop(columns=["Description"]),
                     money_cols=[c for c in rep.monthly_trend.columns if c not in ("Line", "Description")])
    L += ["", "FUNDRAISING EVENTS — TICKET SPLIT (line 6b → line 1)"]
    L += _text_table(rep.ticket_split_table, money_cols=["Line 6b gross", "Contribution portion moved to line 1",
                                                         "Remaining on line 6b"], max_width=60)
    L += ["", "PART III — PROGRAM SERVICES"]
    p3 = rep.part3_lines[["Line", "Program service", "Grants ($)", "Foreign grants", "Expenses ($)"]]
    L += _text_table(p3, whole_cols=["Grants ($)", "Expenses ($)"])
    L += ["", "SCHEDULE O SUPPORT — Line 8 other revenue"]
    L += _text_table(rep.sched_o_line8, money_cols=["Amount"])
    L += ["", "Line 10 — grants by recipient"]
    L += _text_table(rep.sched_o_line10[["Grant Recipient", "Class of activity", "Amount", "Payments",
                                         "Statement periods"]], money_cols=["Amount"])
    L += ["", f"Grantees over ${GRANT_LISTING_THRESHOLD:,} for the year (list in Schedule O)"]
    L += _text_table(rep.sched_o_grantees_over, money_cols=["Amount"])
    L += ["", "Line 16 — other expenses"]
    L += _text_table(rep.sched_o_line16, money_cols=["Amount"])
    L += ["", "Line 20 — other changes in net assets"]
    L += _text_table(rep.sched_o_line20.drop(columns=["Row ID"]), money_cols=["Amount"], max_width=110)
    for k, v in rep.sched_o_text.items():
        L.append(f"  {k}: {v or '(none entered)'}")
    t_ = rep.sched_b_thresholds
    L += ["", "SCHEDULE B SUPPORT — CONTRIBUTORS (line 1)",
          f"  General rule: {fmt_money(t_['general_cents'])}. Special rule (33⅓% support test): greater of $5,000 or "
          f"2% of line 1 ({fmt_money(t_['line1_cents'])}) = {fmt_money(t_['special_cents'])}."]
    L += _text_table(rep.sched_b, money_cols=["Amount"])
    L += ["", "SCHEDULE G TEST"]
    L += _text_table(rep.sched_g, money_cols=["Amount"], max_width=80)
    L += ["", "SCHEDULE A SUPPORT (this year; public support test)"]
    L += _text_table(rep.sched_a, money_cols=["Amount (cents)"], whole_cols=["Whole dollars"])
    L += ["", "SCHEDULE L, PART I SUPPORT (excess benefit transaction)"]
    L += _text_table(rep.sched_l, money_cols=["Amount repaid"], max_width=90)
    L += ["", "ELIGIBILITY"]
    L += _text_table(rep.eligibility, money_cols=["Amount"], max_width=80)
    L += ["", "1099-NEC SUMMARY", f"  Threshold: {rep.nec_info['threshold']} — {rep.nec_info['threshold_note']}"]
    L += _wrap(rep.nec_info["reminders"], 110, "  ")
    L += _text_table(rep.nec, money_cols=["Amount"])
    L += ["", "FUNCTIONAL EXPENSES (information)"]
    L += _text_table(rep.functional_totals, money_cols=["Amount"])
    L += ["", "EXCLUDED ROWS"]
    L += _text_table(rep.exclusions, money_cols=["Amount"], max_width=70)
    L += ["", bar, f"End of {rep.title}", bar]
    return "\n".join(L)


MONEY_FMT = '"$"#,##0.00;[Red]-"$"#,##0.00'
WHOLE_FMT = '"$"#,##0;[Red]-"$"#,##0'
HEADER_FILL = PatternFill("solid", fgColor="1F3864") if PatternFill else None
SECTION_FILL = PatternFill("solid", fgColor="D9E1F2") if PatternFill else None
BLOCKER_FILL = PatternFill("solid", fgColor="F8CBAD") if PatternFill else None
TITLE_FONT = Font(bold=True, size=13) if Font else None
HEADER_FONT = Font(bold=True, color="FFFFFF") if Font else None
WRAP_COLS = {"Form wording", "Treasurer note", "Detail", "Fix", "What it is", "Event Purpose notes",
             "Schedule O explanation", "Reason", "Notes", "Tool 2 Notes", "Description"}


def _set_cell(ws, row: int, col: int, value):
    """Write a value; text is always stored as text (a note or description starting with '=' is not a formula)."""
    cell = ws.cell(row=row, column=col)
    cell.value = value
    if isinstance(value, str) and value[:1] in ("=", "+", "@"):
        cell.data_type = "s"
    return cell


def _write_table(ws, df: pd.DataFrame, start_row: int, title: Optional[str] = None,
                 money_cols=(), whole_cols=(), widths: Dict[int, int] = None, max_width: int = 60) -> int:
    r = start_row
    if title:
        ws.cell(row=r, column=1, value=title).font = TITLE_FONT
        r += 1
    for j, c in enumerate(df.columns, start=1):
        cell = ws.cell(row=r, column=j, value=str(c))
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for rec in df.itertuples(index=False):
        r += 1
        for j, (c, v) in enumerate(zip(df.columns, rec), start=1):
            if v is not None and isinstance(v, float) and pd.isna(v):
                v = None
            if isinstance(v, dt.date):
                v = fmt_date(v)
            cell = _set_cell(ws, r, j, v)
            if c in money_cols and isinstance(v, (int, float)) and not isinstance(v, bool):
                cell.number_format = MONEY_FMT
            elif c in whole_cols and isinstance(v, (int, float)) and not isinstance(v, bool):
                cell.number_format = WHOLE_FMT
            if c in WRAP_COLS or (isinstance(v, str) and len(v) > max_width):
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                cell.alignment = Alignment(vertical="top")
    if widths is not None:
        for j, c in enumerate(df.columns, start=1):
            vals = [len(str(c)) if len(str(c)) < 25 else 12] + [
                len(f"{v:,.2f}") if isinstance(v, float) else len(str(v)) for v in df[c]]
            cap = 70 if c in WRAP_COLS else max_width
            widths[j] = min(max(widths.get(j, 8), max(vals) + 2), cap)
    return r + 2


def _apply_widths(ws, widths: Dict[int, int]):
    for j, w in widths.items():
        ws.column_dimensions[get_column_letter(j)].width = w


def build_excel(rep: AnnualReport) -> bytes:
    if OPENPYXL_ERROR:
        raise RuntimeError(OPENPYXL_ERROR)
    wb = Workbook()

    # 990-EZ Transcription
    ws = wb.active
    ws.title = "990-EZ Transcription"
    ws.cell(row=1, column=1, value=rep.title).font = Font(bold=True, size=14)
    ws.cell(row=2, column=1, value=(f"{ORG_NAME} — whole dollars; totals computed from rounded entries so the form "
                                    f"foots. Line wording: {FORM_REVISION_USED}."))
    t = rep.transcription
    for j, c in enumerate(t.columns, start=1):
        cell = ws.cell(row=4, column=j, value=c)
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
    r = 4
    for rec in t.itertuples(index=False):
        r += 1
        line, wording, value, note = rec
        is_head = not line
        for j, v in enumerate([line, wording, value, note], start=1):
            cell = _set_cell(ws, r, j, v if v != "" else None)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if is_head:
                cell.font = Font(bold=True)
                cell.fill = SECTION_FILL
            if j == 3 and isinstance(v, int) and not isinstance(v, bool):
                cell.number_format = WHOLE_FMT
                cell.alignment = Alignment(horizontal="right", vertical="top")
            if j == 4 and isinstance(v, str) and ("DOES NOT agree" in v or "DIFFERENCE" in v or "UNLABELED" in v):
                cell.fill = BLOCKER_FILL
    for col, w in zip("ABCD", (10, 75, 18, 80)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"

    # Treasurer Notes
    s = wb.create_sheet("Treasurer Notes")
    nf = notes_frame(rep.notes)
    ww: Dict[int, int] = {}
    _write_table(s, nf, 1, None, money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    for col, w in zip("ABCDEFGHI", (26, 10, 14, 60, 14, 7, 18, 70, 60)):
        s.column_dimensions[col].width = w
    for i, sev in enumerate(nf["Severity"], start=2):
        if sev == SEV_BLOCKER:
            for j in range(1, len(nf.columns) + 1):
                s.cell(row=i, column=j).fill = BLOCKER_FILL
    s.freeze_panes = "A2"

    def simple(name, df_, money_cols=(), whole_cols=(), title=None):
        sh = wb.create_sheet(name)
        w_: Dict[int, int] = {}
        _write_table(sh, df_, 1, title, money_cols=money_cols, whole_cols=whole_cols, widths=w_)
        _apply_widths(sh, w_)
        sh.freeze_panes = "A3" if title else "A2"
        return sh

    simple("Part I Detail", rep.part1_detail, money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"])
    simple("Monthly Trend", rep.monthly_trend,
           money_cols=[c for c in rep.monthly_trend.columns if c not in ("Line", "Description")])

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
    s.freeze_panes = "A6"

    s = wb.create_sheet("Schedule O")
    ww = {}
    r = _write_table(s, rep.sched_o_line8, 1, "Line 8 — Other revenue", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_line10.drop(columns=["Labels"]), r, "Line 10 — Grants by recipient",
                     money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_grantees_over, r, f"Grantees over ${GRANT_LISTING_THRESHOLD:,} (list in Schedule O)",
                     money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_line16, r, "Line 16 — Other expenses (largest first)", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_o_line20, r, "Line 20 — Other changes in net assets", money_cols=["Amount"], widths=ww)
    txt = pd.DataFrame([{"Item": k, "Explanation": v} for k, v in rep.sched_o_text.items()])
    _write_table(s, txt, r, "Narrative explanations", widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A3"

    s = wb.create_sheet("Schedule B")
    ww = {}
    t_ = rep.sched_b_thresholds
    s.cell(row=1, column=1, value=(f"General rule: {fmt_money(t_['general_cents'])}. Special rule (33⅓% test): greater of "
                                   f"$5,000 or 2% of line 1 = {fmt_money(t_['special_cents'])}.")).font = Font(bold=True)
    _write_table(s, rep.sched_b, 3, None, money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A4"

    s = wb.create_sheet("1099-NEC")
    ww = {}
    s.cell(row=1, column=1, value=f"Threshold {rep.nec_info['threshold']}. {rep.nec_info['reminders']}").font = Font(bold=True)
    _write_table(s, rep.nec, 3, None, money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A4"

    simple("Exclusions", rep.exclusions, money_cols=["Amount"])
    simple("All Transactions", transactions_export(rep.transactions), money_cols=["Amount"])

    s = wb.create_sheet("Other Schedules")
    ww = {}
    r = _write_table(s, rep.sched_g, 1, "Schedule G test", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.sched_a, r, "Schedule A support (this year; line 20 excluded)",
                     money_cols=["Amount (cents)"], whole_cols=["Whole dollars"], widths=ww)
    r = _write_table(s, rep.sched_l, r, "Schedule L, Part I support", money_cols=["Amount repaid"], widths=ww)
    r = _write_table(s, rep.eligibility, r, "Form 990-EZ eligibility", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.ticket_split_table, r, "Fundraising-event ticket split", widths=ww,
                     money_cols=["Line 6b gross", "Contribution portion moved to line 1", "Remaining on line 6b"])
    r = _write_table(s, rep.functional_totals, r, "Functional expense totals", money_cols=["Amount"], widths=ww)
    r = _write_table(s, rep.functional_by_line, r, "Functional expenses by 990-EZ line", widths=ww,
                     money_cols=[c for c in rep.functional_by_line.columns if c != "990-EZ line"])
    _write_table(s, rep.form990_line_detail, r, "Form 990 line detail", money_cols=["Amount"], widths=ww)
    _apply_widths(s, ww)
    s.freeze_panes = "A3"

    simple("Coverage", rep.coverage, money_cols=["Deposits", "Withdrawals"])
    simple("Note Detail", note_detail_frame(rep), money_cols=["Amount"])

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
            out[c] = out[c].map(lambda v: "" if v is None or isinstance(v, str) or pd.isna(v)
                                else fmt_money(dollars_to_cents(v)))
        elif c in whole_cols:
            out[c] = out[c].map(lambda v: "" if v is None or isinstance(v, str) or pd.isna(v) else fmt_whole(v))
        elif out[c].dtype == object:
            out[c] = out[c].map(lambda v: "" if v is None else (fmt_date(v) if isinstance(v, dt.date) else str(v)))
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


def _show_notes(notes: List[Note], groups: Optional[List[str]] = None):
    for g in groups or GROUP_ORDER:
        items = [c for c in notes if c.group == g]
        if not items:
            continue
        nb_ = sum(c.severity == SEV_BLOCKER for c in items)
        st.markdown(f"**{g}** ({len(items)})")
        st.dataframe(display_frame(notes_frame(items).drop(columns=["Group"]), money_cols=["Amount"]),
                     hide_index=True)
        if g == GROUP_BLOCKERS and nb_:
            st.caption("Each blocker must be fixed (or deliberately accepted with the CPA) before filing.")


def main():
    st.set_page_config(page_title=APP_NAME, layout="wide")
    check_password()
    if OPENPYXL_ERROR:
        st.warning(OPENPYXL_ERROR + " Everything except the Excel download works in the meantime.")

    st.title(APP_NAME)
    st.write(
        "Upload the statement-period CSVs from **Tool 1**. The app produces a **Form 990-EZ transcription sheet** "
        "(whole dollars, in form order), **Notes to the Treasurer**, and supporting detail. Nothing is stored — all "
        "processing happens in memory."
    )

    # ---------------- Upload ----------------
    uploads = st.file_uploader("Tool 1 exports: FAOA_Monthly_Financial_Activity_Report_YYYY_MM.csv",
                               type=["csv"], accept_multiple_files=True)
    st.caption("Each file is one bank statement period (e.g. the July file runs about June 22 – July 17). To capture "
               "late-December activity, also upload the following January's statement; its next-year rows are "
               "excluded automatically.")
    if not uploads:
        st.info("Upload at least one CSV to continue.")
        st.stop()
    names = unique_names([f.name for f in uploads])
    files = [read_monthly_csv(f.getvalue(), n) for f, n in zip(uploads, names)]
    for f in files:
        if f.error:
            st.error(f"**{f.name}** was not used: {f.error}")

    dups = find_duplicate_months(files)
    keep: Dict[Tuple[int, int], str] = {}
    if dups:
        st.warning("Two files carry the same statement period (Year/Month). Choose which file to keep for each.")
        choose = "— choose a file —"
        for ym, nms in sorted(dups.items()):
            pick = st.selectbox(f"{MONTH_ABBR.get(ym[1], ym[1])} {ym[0]} — keep which file?", [choose] + nms,
                                key=f"dup_{ym[0]}_{ym[1]}")
            if pick != choose:
                keep[ym] = pick
    combined, unresolved = combine_files(files, keep)
    if unresolved:
        st.error("Choose a file for each duplicated statement period above to continue.")
        st.stop()
    if combined.empty:
        st.error("No usable rows in the uploaded files.")
        st.stop()

    df0 = prepare_transactions(combined)
    years = candidate_tax_years(df0)
    dflt = default_tax_year(df0)
    c1, c2 = st.columns([1, 3])
    with c1:
        tax_year = st.selectbox("Tax year", years or [dflt], index=(years.index(dflt) if dflt in years else 0))
    with c2:
        include_other = st.toggle(f"Include rows dated outside {tax_year}", value=False,
                                  help="Off (recommended): rows dated in another year are excluded and listed.")

    # ---------------- 1. Ingest ----------------
    st.header("1. Ingest — coverage and blockers")
    with st.expander("Exclude specific rows (reason required)"):
        st.caption("Use this for rows Tool 1 got wrong, e.g. an internal transfer between FAOA accounts. "
                   "**Preferred fix: re-run the statement in Tool 1 and upload it again.** Every exclusion is listed "
                   "in the Notes and the Excel output.")
        dup_copies = st.checkbox("Exclude extra copies of cross-file duplicates (keeps the copy from the earliest "
                                 "statement file)", value=False, key="dupcopies")
        base = df0[df0["_amount_ok"] & df0["_ym_ok"]]
        ed = pd.DataFrame({"Row ID": base["Row ID"], "Date": base["Date"], "Description": base["Description"],
                           "Amount": base["_cents"] / 100, "990-EZ line": base["_ez"],
                           "Label": base["_label_any"], "Exclude": False, "Reason": ""})
        edited = st.data_editor(ed, key="excl", hide_index=True,
                                disabled=["Row ID", "Date", "Description", "Amount", "990-EZ line", "Label"],
                                column_config={"Amount": st.column_config.NumberColumn(format="$%.2f")})
        exclusions = {r["Row ID"]: (r.get("Reason") or "") for r in edited.to_dict("records") if r.get("Exclude")}
    df, dup_table, ignored = apply_scope(df0, tax_year, include_other, exclusions, dup_copies)
    cov = file_coverage(df)
    pre = ingest_notes(files, df, cov, dup_table, tax_year, keep, include_other, ignored)

    st.dataframe(display_frame(cov, money_cols=["Deposits", "Withdrawals"]), hide_index=True)
    if not dup_table.empty:
        st.markdown("**Transactions found in more than one file**")
        st.dataframe(display_frame(dup_table, money_cols=["Amount"]), hide_index=True)
    ing_block = [c for c in pre if c.group == GROUP_BLOCKERS]
    if ing_block:
        st.error(f"{len(ing_block)} ingest blocker(s):")
        st.dataframe(display_frame(notes_frame(ing_block).drop(columns=["Group"]), money_cols=["Amount"]),
                     hide_index=True)
    else:
        st.success("No ingest blockers.")
    usable0 = df[df["_used"]]

    # ---------------- 2. Inputs ----------------
    st.header("2. Inputs that aren't in the bank data")
    inputs = ReportInputs()

    with st.expander("Fundraising events — contribution portion of tickets/registrations (line 6b → line 1)"):
        events = event_income_by_label(usable0)
        if events.empty:
            st.write("No line 6b fundraising-event income in the data.")
        else:
            st.caption("For each event, enter the part of what attendees paid above the value they received "
                       "(ticket price minus the per-ticket value Tool 1 recorded in Event Purpose). It moves from "
                       "line 6b to line 1 and into the 6b parenthetical. Leave 0 if none.")
            for _, r in events.iterrows():
                a, b = st.columns([3, 2])
                with a:
                    st.markdown(f"**{r['Label']}** — {r['Rows']} deposit(s), line 6b gross "
                                f"{fmt_money(r['Line 6b gross (cents)'])}")
                    st.caption(f"Event Purpose notes: {r['Event Purpose notes'] or '(none)'}")
                with b:
                    inputs.ticket_splits[r["Label"]] = _money_input("Contribution portion ($)", f"split_{r['Label']}")

    with st.expander("Lines 5b and 7b (not in bank data)"):
        inputs.line_5b = _money_input("Line 5b — cost or other basis and sales expenses of assets sold", "l5b")
        inputs.line_7b = _money_input("Line 7b — cost of goods sold", "l7b")

    with st.expander("Part II — Balance sheet (beginning and end of year)", expanded=True):
        st.caption("Line 22: each bank/investment account's balance on January 1 and December 31; they are summed.")
        acct_default = pd.DataFrame([{"Account": a, "Beginning of year": 0.0, "End of year": 0.0}
                                     for a in DEFAULT_BANK_ACCOUNTS])
        accts = st.data_editor(acct_default, num_rows="dynamic", key="accounts", hide_index=True)
        inputs.bank_accounts = [{"Account": a.get("Account", "") or "",
                                 "boy": dollars_to_cents(a.get("Beginning of year") or 0),
                                 "eoy": dollars_to_cents(a.get("End of year") or 0)}
                                for a in accts.to_dict("records")]
        st.write(f"Line 22 — (A) {fmt_money(sum(a['boy'] for a in inputs.bank_accounts))}, "
                 f"(B) {fmt_money(sum(a['eoy'] for a in inputs.bank_accounts))}")
        a, b = st.columns(2)
        with a:
            l23a = _money_input("Line 23 land & buildings — (A) beginning", "l23a")
            l24a = _money_input("Line 24 other assets — (A) beginning", "l24a")
            l26a = _money_input("Line 26 total liabilities — (A) beginning", "l26a")
        with b:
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
        l20_data = int(usable0.loc[usable0["_on_line20"], "_report_cents"].sum())
        st.write(f"Line 20 from the data (990-EZ code 20 rows): **{fmt_money(l20_data)}**")
        inputs.line_20_adjustment = _money_input("Line 20 — optional manual adjustment (added to the data)", "l20adj")
        if inputs.line_20_adjustment:
            inputs.line_20_adjustment_explanation = st.text_area("Schedule O explanation for the adjustment", key="l20x")

    progs = program_summary(usable0)
    with st.expander("Part III — Program service accomplishments", expanded=True):
        inputs.primary_purpose = st.text_area(PART_III_PURPOSE_LABEL, key="purpose")
        named = [p for p in progs["Program service"].tolist() if p != BLANK_PROGRAM_SERVICE] if not progs.empty else []
        st.caption("Top three programs by expense go on lines 28–30; the rest are combined on line 31. "
                   "Describe what was done and the number of persons benefited.")
        for i, name in enumerate(named[:3]):
            row_ = progs[progs["Program service"] == name].iloc[0]
            st.markdown(f"**Line {PART_III_TOP_LINES[i]}: {name}** — expenses {fmt_money(row_['Expenses (cents)'])}, "
                        f"grants {fmt_money(row_['Grants (cents)'])}")
            note = " ".join(v for k, v in PROGRAM_NOTES.items() if k.lower() in name.lower())
            if note:
                st.caption(note)
            inputs.program_descriptions[name] = st.text_area(f"Description — {name}", key=f"pdesc_{name}")
            inputs.program_foreign[name] = st.checkbox("Includes foreign grants", key=f"pforeign_{name}")
        others_ = [p for p in progs["Program service"].tolist() if p not in named[:3]] if not progs.empty else []
        if others_:
            st.markdown(f"**Line 31 (other program services):** {', '.join(others_)}")
            inputs.program_descriptions["__other__"] = st.text_area("Description — other program services (Schedule O)",
                                                                    key="pdesc_other")
            for name in others_:
                inputs.program_foreign[name] = st.checkbox(f"{name} includes foreign grants", key=f"pforeign_{name}")

    grants = grant_summary(usable0)
    over = grants[(grants["Amount (cents)"] > GRANT_LISTING_THRESHOLD * 100) & (grants["Grant Recipient"] != "(no recipient)")]
    if not over.empty:
        with st.expander(f"Schedule O — grantees over ${GRANT_LISTING_THRESHOLD:,} (details)", expanded=True):
            st.caption("Organizations: give the address. Individuals: note any relationship to a FAOA insider "
                       "(defaults to the note Tool 1 recorded after the name).")
            base_ = pd.DataFrame([{"Grant Recipient": r["Grant Recipient"], "Amount": fmt_money(r["Amount (cents)"]),
                                   "Type": "", "Address": "", "Relationship": r["Tool 1 note"]}
                                  for _, r in over.iterrows()])
            edited_g = st.data_editor(
                base_, key="grantees", hide_index=True, disabled=["Grant Recipient", "Amount"],
                column_config={"Type": st.column_config.SelectboxColumn("Type", options=["Individual", "Organization"])})
            for rec in edited_g.to_dict("records"):
                inputs.grantee_details[rec["Grant Recipient"]] = {
                    "Type": rec.get("Type") or "", "Address": rec.get("Address") or "",
                    "Relationship": rec.get("Relationship") or ""}

    with st.expander("Part IV — Officers, directors, trustees, and key employees", expanded=True):
        st.caption(f"List every officer and director, even if unpaid (enter 0). **Do not list the Chief of Staff "
                   f"({CHIEF_OF_STAFF_NAME})** — the board decided the role is a part-time contractor, not an officer "
                   "or key employee; her pay is on line 13 and in the 1099-NEC summary.")
        off_default = pd.DataFrame([{"Name": "", "Title": "", "Hours": 0.0, "Compensation": 0.0, "Benefits": 0.0,
                                     "Other": 0.0}])
        off = st.data_editor(off_default, num_rows="dynamic", key="officers", hide_index=True,
                             column_config={
                                 "Hours": st.column_config.NumberColumn(PART_IV_COLUMNS["b"][:30] + "…"),
                                 "Compensation": st.column_config.NumberColumn("(c) Reportable compensation"),
                                 "Benefits": st.column_config.NumberColumn("(d) Benefits & deferred comp"),
                                 "Other": st.column_config.NumberColumn("(e) Other compensation")})
        inputs.officers = [r for r in off.to_dict("records") if str(r.get("Name") or "").strip()]

    suggestions = suggest_answers(usable0, tax_year)
    with st.expander("Parts V and VI — other information (answers)"):
        st.caption("Suggested answers are pre-filled where the data can inform them; the reason is shown under each. "
                   "Everything else is yours to answer.")
        for ln, wording, kind in PART_V_VI_QUESTIONS:
            if ln == PART_VI_FIRST_LINE:
                st.markdown(f"**{PART_VI_TITLE}**")
            sg = suggestions.get(ln)
            label = f"Line {ln.replace('-', ' §')}: {wording}"
            if kind == "yn":
                opts = ["", "Yes", "No"]
                idx = opts.index(sg["answer"]) if sg and sg["answer"] in opts else 0
                inputs.answers[ln] = st.selectbox(label, opts, index=idx, key=f"q_{ln}")
            elif kind == "amount":
                default = float(sg["answer"]) if sg and str(sg["answer"]).replace(".", "").isdigit() else 0.0
                v = st.number_input(label, value=default, step=1.0, format="%.0f", key=f"q_{ln}")
                inputs.answers[ln] = str(int(round(v))) if v else ("0" if sg else "")
            else:
                inputs.answers[ln] = st.text_input(label, value=sg["answer"] if sg else "", key=f"q_{ln}")
            if sg:
                st.caption(f"Suggested: **{sg['answer'] or '(none)'}** — {sg['why']}"
                           + (" *Confirm with CPA.*" if sg["cpa"] and "confirm with cpa" not in sg["why"].lower()
                              else ""))

    rep = build_report(df, inputs, tax_year, pre, cov, dup_table)

    # ---------------- 3. Transcription ----------------
    st.header(f"3. Form 990-EZ transcription sheet — tax year {tax_year}")
    nb_ = sum(c.severity == SEV_BLOCKER for c in rep.notes)
    nr_ = sum(c.severity == SEV_REVIEW for c in rep.notes)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total revenue (line 9)", fmt_whole(rep.part1_dollars["9"]))
    m2.metric("Total expenses (line 17)", fmt_whole(rep.part1_dollars["17"]))
    m3.metric("Gross receipts (Item L)", fmt_whole(rep.part1_dollars["L"]))
    m4.metric("Line 27(B) − line 21", fmt_whole(rep.reconciliation["diff_dollars"]))
    if rep.reconciliation["diff_cents"] != 0:
        st.error(f"**Part II does not reconcile:** line 27(B) {fmt_whole(rep.reconciliation['line27b_dollars'])} vs "
                 f"line 21 {fmt_whole(rep.reconciliation['line21_dollars'])} (difference "
                 f"{fmt_money(rep.reconciliation['diff_cents'])}). On a cash basis this usually means a missing "
                 "statement, a duplicate, an other-year row, or an internal transfer counted as an expense.")
    elif rep.reconciliation["diff_dollars"] != 0:
        st.warning(f"Part II agrees in cents but whole-dollar rounding leaves a {fmt_whole(rep.reconciliation['diff_dollars'])} "
                   "difference — ask the CPA which entry to adjust.")
    else:
        st.success("Part II line 27(B) agrees with line 21.")
    if nb_:
        st.error(f"{nb_} blocker(s) and {nr_} review item(s) — see Notes to the Treasurer below before filing.")
    st.caption("Whole dollars. Totals (5c, 6d, 7c, 9, 17, 18, 21, L) are computed from the rounded entries so the "
               "form foots. Section rows have no line number.")
    st.dataframe(transcription_display(rep), hide_index=True, height=min(38 * (len(rep.transcription) + 1), 1400))

    # ---------------- 4. Notes ----------------
    st.header("4. Notes to the Treasurer")
    _show_notes(rep.notes)
    with st.expander("Transactions behind each note"):
        st.dataframe(display_frame(note_detail_frame(rep), money_cols=["Amount"]), hide_index=True)

    # ---------------- 5. Supporting detail ----------------
    st.header("5. Supporting detail")
    tabs = st.tabs(["Part I (cents)", "Trend by statement period", "Part III", "Schedule O", "Schedules B / G / A / L",
                    "1099-NEC", "Exclusions", "Transactions"])
    with tabs[0]:
        st.dataframe(display_frame(rep.part1_detail, money_cols=["Amount (cents)"], whole_cols=["Whole-dollar entry"]),
                     hide_index=True)
        if not rep.ticket_split_table.empty:
            st.markdown("**Ticket split applied**")
            st.dataframe(display_frame(rep.ticket_split_table, money_cols=[
                "Line 6b gross", "Contribution portion moved to line 1", "Remaining on line 6b"]), hide_index=True)
    with tabs[1]:
        st.dataframe(display_frame(rep.monthly_trend, money_cols=[c for c in rep.monthly_trend.columns
                                                                  if c not in ("Line", "Description")]),
                     hide_index=True)
    with tabs[2]:
        p3 = rep.part3_lines[["Line", "Program service", "Description", "Grants ($)", "Foreign grants", "Expenses ($)"]]
        st.dataframe(display_frame(p3, whole_cols=["Grants ($)", "Expenses ($)"]), hide_index=True)
    with tabs[3]:
        st.markdown("**Line 8 — Other revenue**")
        st.dataframe(display_frame(rep.sched_o_line8, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Line 10 — Grants by recipient**")
        st.dataframe(display_frame(rep.sched_o_line10, money_cols=["Amount"]), hide_index=True)
        st.markdown(f"**Grantees over ${GRANT_LISTING_THRESHOLD:,}**")
        st.dataframe(display_frame(rep.sched_o_grantees_over, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Line 16 — Other expenses (largest first)**")
        st.dataframe(display_frame(rep.sched_o_line16, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Line 20 — Other changes in net assets**")
        st.dataframe(display_frame(rep.sched_o_line20, money_cols=["Amount"]), hide_index=True)
        for k, v in rep.sched_o_text.items():
            st.write(f"**{k}:** {v or '(none entered)'}")
    with tabs[4]:
        t_ = rep.sched_b_thresholds
        st.markdown(f"**Schedule B** — general rule {fmt_money(t_['general_cents'])}; special rule (33⅓% support test) "
                    f"greater of $5,000 or 2% of line 1 = {fmt_money(t_['special_cents'])}.")
        st.dataframe(display_frame(rep.sched_b, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Schedule G**")
        st.dataframe(display_frame(rep.sched_g, money_cols=["Amount"]), hide_index=True)
        st.markdown("**Schedule A support (this year; line 20 excluded)**")
        st.dataframe(display_frame(rep.sched_a, money_cols=["Amount (cents)"], whole_cols=["Whole dollars"]),
                     hide_index=True)
        st.markdown("**Schedule L, Part I support**")
        st.dataframe(display_frame(rep.sched_l, money_cols=["Amount repaid"]), hide_index=True)
        st.markdown("**Eligibility**")
        st.dataframe(display_frame(rep.eligibility, money_cols=["Amount"]), hide_index=True)
        with st.expander("Functional totals (information)"):
            st.dataframe(display_frame(rep.functional_totals, money_cols=["Amount"]), hide_index=True)
            st.dataframe(display_frame(rep.functional_by_line, money_cols=[c for c in rep.functional_by_line.columns
                                                                            if c != "990-EZ line"]), hide_index=True)
            st.dataframe(display_frame(rep.form990_line_detail, money_cols=["Amount"]), hide_index=True)
    with tabs[5]:
        st.markdown(f"Threshold **{rep.nec_info['threshold']}** — {rep.nec_info['threshold_note']}")
        st.info(rep.nec_info["reminders"])
        st.dataframe(display_frame(rep.nec, money_cols=["Amount"]), hide_index=True)
    with tabs[6]:
        st.dataframe(display_frame(rep.exclusions, money_cols=["Amount"]), hide_index=True)
    with tabs[7]:
        st.dataframe(display_frame(transactions_export(rep.transactions), money_cols=["Amount"]), hide_index=True)

    st.header("6. Download")
    d1, d2, d3 = st.columns(3)
    with d1:
        if OPENPYXL_ERROR:
            st.error(OPENPYXL_ERROR)
        else:
            st.download_button("Excel workbook (.xlsx)", data=build_excel(rep),
                               file_name=f"FAOA_Form_990-EZ_{tax_year}.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with d2:
        st.download_button("Text report (.txt)", data=build_text_report(rep).encode("utf-8"),
                           file_name=f"FAOA_Form_990-EZ_Tax_Year_{tax_year}.txt", mime="text/plain")
    with d3:
        st.download_button("Combined transactions (.csv)", data=build_csv(rep),
                           file_name=f"FAOA_Combined_Transactions_{tax_year}.csv", mime="text/csv")


if __name__ == "__main__" and st is not None:
    main()
