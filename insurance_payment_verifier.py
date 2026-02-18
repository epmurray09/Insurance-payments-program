#!/usr/bin/env python3
"""
Insurance payment verification v1
==========================
Compares actual insurance payments / EOBs against contracted rates to
identify underpayments, overpayments, and correctly paid claims.

Subcommands
-----------
  init               Create sample data files to get started quickly
  import-contracts   Import / merge a contracts CSV into the database
  import-bills       Import / merge a bills (payments received) CSV
  compare            Run the full comparison report
  summary            High-level summary statistics by payer
  export             Export the discrepancy report to CSV

Underpayment threshold filters (usable on compare, summary, export):
  --min-shortfall N      Only flag underpayments short by at least $N
  --min-shortfall-pct N  Only flag underpayments short by at least N% of the contracted rate
  Both filters can be combined (a claim must satisfy both to be flagged).
  add-contract       Add a single contract rate interactively
  add-bill           Add a single payment record interactively
  list-contracts     Print all stored contract rates
  list-bills         Print all stored payment records

Data files (stored in the same directory as this script)
-----------
  contracts.csv  — Contracted rates per insurer and CPT procedure code
  bills.csv      — Actual payments / EOBs received from insurers

Column layouts
--------------
contracts.csv:
  insurance_company, procedure_code, procedure_description,
  contracted_rate, effective_date, expiration_date

bills.csv:
  payment_id, insurance_company, claim_id, patient_id,
  procedure_code, date_of_service, billed_amount, paid_amount,
  payment_date, adjustment_reason
"""

import csv
import os
import sys
import argparse
from datetime import date, datetime
from collections import defaultdict

# ── File locations ──────────────────────────────────────────────────────────
SCRIPT_DIR     = os.path.dirname(os.path.abspath(__file__))
CONTRACTS_FILE = os.path.join(SCRIPT_DIR, "contracts.csv")
BILLS_FILE     = os.path.join(SCRIPT_DIR, "bills.csv")

# Payments within ±TOLERANCE of the contracted rate are considered "correct"
TOLERANCE = 0.01

# ── Terminal colour helpers ──────────────────────────────────────────────────
try:
    _USE_COLOR = sys.stdout.isatty()
except Exception:
    _USE_COLOR = False

def _color(text, code):
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else str(text)

def red(t):    return _color(t, "31")
def green(t):  return _color(t, "32")
def yellow(t): return _color(t, "33")
def cyan(t):   return _color(t, "36")
def bold(t):   return _color(t, "1")

# ── CSV schema definitions ───────────────────────────────────────────────────
CONTRACTS_FIELDS = [
    "insurance_company",      # e.g. "BlueCross BlueShield"
    "procedure_code",         # CPT code, e.g. "99213"
    "procedure_description",  # Human-readable service name
    "contracted_rate",        # Dollar amount the payer agreed to pay
    "effective_date",         # YYYY-MM-DD
    "expiration_date",        # YYYY-MM-DD  (leave blank if open-ended)
]

BILLS_FIELDS = [
    "payment_id",             # Unique identifier for this record
    "insurance_company",      # Must match a name in contracts.csv
    "claim_id",               # Payer's claim / EOB reference number
    "patient_id",             # Internal patient identifier (optional)
    "procedure_code",         # CPT code
    "date_of_service",        # YYYY-MM-DD
    "billed_amount",          # Amount you billed
    "paid_amount",            # Amount actually paid by the insurer
    "payment_date",           # YYYY-MM-DD
    "adjustment_reason",      # Payer adjustment/denial code (optional)
]

# ── Generic CSV I/O ──────────────────────────────────────────────────────────

def _read_csv(filepath, required_fields, allow_missing=False):
    """Return list-of-dicts from *filepath*.  Exits on schema errors unless
    allow_missing=True (used during flexible import mapping)."""
    if not os.path.exists(filepath):
        if allow_missing:
            return []
        print(red(f"File not found: {filepath}"))
        print(f"Run  {bold('python insurance_payment_verifier.py init')}  to create sample files.")
        sys.exit(1)
    rows = []
    with open(filepath, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = set(required_fields) - set(reader.fieldnames or [])
        if missing and not allow_missing:
            print(red(f"Missing columns in {os.path.basename(filepath)}: {', '.join(sorted(missing))}"))
            sys.exit(1)
        for row in reader:
            rows.append({k.strip(): (v or "").strip() for k, v in row.items()})
    return rows


def _write_csv(filepath, fields, rows):
    """Overwrite *filepath* with *rows* using *fields* as the column order."""
    with open(filepath, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _append_row(filepath, fields, row_dict):
    """Append one row; write header if the file is new."""
    write_header = not os.path.exists(filepath)
    with open(filepath, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        writer.writerow(row_dict)

# ── Flexible import helpers ───────────────────────────────────────────────────

# Maps common alternate column names → our canonical field names
_CONTRACT_ALIASES = {
    "payer":              "insurance_company",
    "insurer":            "insurance_company",
    "carrier":            "insurance_company",
    "insurance":          "insurance_company",
    "company":            "insurance_company",
    "cpt":                "procedure_code",
    "cpt_code":           "procedure_code",
    "code":               "procedure_code",
    "procedure":          "procedure_code",
    "description":        "procedure_description",
    "desc":               "procedure_description",
    "service":            "procedure_description",
    "rate":               "contracted_rate",
    "allowed":            "contracted_rate",
    "allowed_amount":     "contracted_rate",
    "contract_rate":      "contracted_rate",
    "effective":          "effective_date",
    "start_date":         "effective_date",
    "start":              "effective_date",
    "expiration":         "expiration_date",
    "end_date":           "expiration_date",
    "end":                "expiration_date",
}

_BILL_ALIASES = {
    "id":                 "payment_id",
    "pay_id":             "payment_id",
    "record_id":          "payment_id",
    "payer":              "insurance_company",
    "insurer":            "insurance_company",
    "carrier":            "insurance_company",
    "insurance":          "insurance_company",
    "eob":                "claim_id",
    "claim_number":       "claim_id",
    "claim_ref":          "claim_id",
    "patient":            "patient_id",
    "mrn":                "patient_id",
    "member_id":          "patient_id",
    "cpt":                "procedure_code",
    "cpt_code":           "procedure_code",
    "code":               "procedure_code",
    "procedure":          "procedure_code",
    "dos":                "date_of_service",
    "service_date":       "date_of_service",
    "date_served":        "date_of_service",
    "billed":             "billed_amount",
    "charge":             "billed_amount",
    "charged":            "billed_amount",
    "paid":               "paid_amount",
    "payment":            "paid_amount",
    "reimbursement":      "paid_amount",
    "check_date":         "payment_date",
    "remit_date":         "payment_date",
    "remittance_date":    "payment_date",
    "adj_code":           "adjustment_reason",
    "denial_code":        "adjustment_reason",
    "remark_code":        "adjustment_reason",
}


def _map_columns(src_fields, aliases, canonical_fields):
    """
    Return a mapping {src_col: canonical_col} for columns that can be
    automatically matched (exact match or alias).  Unrecognised columns
    are left out.
    """
    mapping = {}
    for col in src_fields:
        normalised = col.strip().lower().replace(" ", "_").replace("-", "_")
        # Exact match to canonical field
        if normalised in canonical_fields:
            mapping[col] = normalised
        # Alias match
        elif normalised in aliases:
            mapping[col] = aliases[normalised]
    return mapping


def _apply_mapping(rows, col_map):
    """Translate each row's keys according to col_map."""
    out = []
    for row in rows:
        new = {}
        for src, dst in col_map.items():
            if src in row:
                new[dst] = row[src]
        out.append(new)
    return out

# ── Import subcommand helpers ────────────────────────────────────────────────

def _detect_delimiter(filepath):
    """Sniff whether a file is comma- or tab-separated."""
    with open(filepath, newline="", encoding="utf-8-sig") as fh:
        sample = fh.read(4096)
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t|;")
        return dialect.delimiter
    except csv.Error:
        return ","


def _read_raw_csv(filepath):
    """Read any CSV/TSV and return (fieldnames, rows)."""
    delim = _detect_delimiter(filepath)
    rows = []
    with open(filepath, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh, delimiter=delim)
        fields = list(reader.fieldnames or [])
        for row in reader:
            rows.append({k.strip(): (v or "").strip() for k, v in row.items()})
    return fields, rows


def _prompt_manual_mapping(src_fields, canonical_fields, existing_map):
    """
    For fields not auto-mapped, prompt the user to specify the matching
    source column.  Returns an updated mapping dict.
    """
    unmapped_canonical = [f for f in canonical_fields if f not in existing_map.values()]
    if not unmapped_canonical:
        return existing_map

    print(f"\nSource file columns: {', '.join(src_fields)}")
    print("The following required fields could not be auto-matched:\n")
    mapping = dict(existing_map)
    for field in unmapped_canonical:
        while True:
            val = input(
                f"  Map '{field}' to source column (leave blank to skip): "
            ).strip()
            if val == "" or val in src_fields:
                if val:
                    mapping[val] = field
                break
            print(f"  Column '{val}' not found. Available: {', '.join(src_fields)}")
    return mapping


def _merge_into_file(filepath, canonical_fields, new_rows, key_fields):
    """
    Merge *new_rows* into *filepath*.  Existing rows whose key_fields
    already match are updated in place; genuinely new rows are appended.
    Returns (added, updated) counts.
    """
    existing = _read_csv(filepath, [], allow_missing=True) if os.path.exists(filepath) else []

    def row_key(r):
        return tuple(r.get(f, "").lower() for f in key_fields)

    index = {row_key(r): i for i, r in enumerate(existing)}
    added = updated = 0

    for row in new_rows:
        k = row_key(row)
        if k in index:
            existing[index[k]].update(row)
            updated += 1
        else:
            existing.append(row)
            added += 1

    _write_csv(filepath, canonical_fields, existing)
    return added, updated

# ── Business logic ───────────────────────────────────────────────────────────

def _build_contract_lookup(contracts):
    """
    Build lookup: (insurance_company_lower, procedure_code) → contract row.
    When duplicate keys exist (e.g. date ranges), keep the most recent.
    """
    lookup = {}
    for c in contracts:
        key = (c.get("insurance_company", "").strip().lower(),
               c.get("procedure_code", "").strip())
        try:
            eff = datetime.strptime(c.get("effective_date", "").strip(), "%Y-%m-%d").date()
        except (ValueError, AttributeError):
            eff = date.min
        existing = lookup.get(key)
        if existing is None or eff > existing[0]:
            lookup[key] = (eff, c)
    return {k: v[1] for k, v in lookup.items()}


def _compare(bills, contract_lookup):
    """
    Join each bill record to its contract and classify:
      OK           — paid within TOLERANCE of contracted rate
      UNDERPAID    — paid less than contracted rate  ← flagged
      OVERPAID     — paid more than contracted rate
      NO CONTRACT  — no matching contract found

    Returns list of result dicts.
    """
    results = []
    for p in bills:
        company = p.get("insurance_company", "").strip()
        code    = p.get("procedure_code", "").strip()
        key     = (company.lower(), code)
        contract = contract_lookup.get(key)

        try:
            paid = float(p.get("paid_amount", 0))
        except (ValueError, TypeError):
            paid = 0.0

        try:
            billed = float(p.get("billed_amount", 0))
        except (ValueError, TypeError):
            billed = 0.0

        if contract is None:
            contracted_rate = None
            variance        = None
            status          = "NO CONTRACT"
            desc            = ""
        else:
            desc = contract.get("procedure_description", "")
            try:
                contracted_rate = float(contract.get("contracted_rate", ""))
            except (ValueError, TypeError):
                contracted_rate = None
                variance        = None
                status          = "BAD RATE DATA"
            else:
                variance = paid - contracted_rate
                if abs(variance) <= TOLERANCE:
                    status = "OK"
                elif variance < 0:
                    status = "UNDERPAID"    # ← flagged as underpayment
                else:
                    status = "OVERPAID"

        results.append({
            "payment_id":            p.get("payment_id", "").strip(),
            "insurance_company":     company,
            "claim_id":              p.get("claim_id", "").strip(),
            "patient_id":            p.get("patient_id", "").strip(),
            "procedure_code":        code,
            "procedure_description": desc,
            "date_of_service":       p.get("date_of_service", "").strip(),
            "billed_amount":         billed,
            "contracted_rate":       contracted_rate,
            "paid_amount":           paid,
            "variance":              variance,
            "status":                status,
            "adjustment_reason":     p.get("adjustment_reason", "").strip(),
        })
    return results


def _apply_underpayment_thresholds(results, min_dollar=None, min_pct=None):
    """
    From *results*, return only UNDERPAID rows that clear both threshold filters.

    min_dollar : keep only claims where  abs(variance) >= min_dollar
    min_pct    : keep only claims where  abs(variance) / contracted_rate * 100 >= min_pct

    Passing None for either threshold disables that check.
    Both conditions must be satisfied when both are provided.
    """
    out = []
    for r in results:
        if r["status"] != "UNDERPAID" or r["variance"] is None:
            continue
        shortfall = abs(r["variance"])
        if min_dollar is not None and shortfall < min_dollar:
            continue
        if min_pct is not None and r["contracted_rate"]:
            pct_short = shortfall / r["contracted_rate"] * 100
            if pct_short < min_pct:
                continue
        out.append(r)
    return out

# ── Formatting helpers ────────────────────────────────────────────────────────

def _fmt_dollar(val):
    if val is None:
        return "N/A"
    return f"${val:,.2f}"


def _status_colored(status):
    mapping = {
        "OK":           green,
        "UNDERPAID":    red,
        "OVERPAID":     yellow,
        "NO CONTRACT":  cyan,
        "BAD RATE DATA": cyan,
    }
    return mapping.get(status, str)(status)


def _print_results_table(results):
    col_w = dict(pay_id=10, company=22, claim=14, code=7,
                 dos=12, billed=9, contracted=12, paid=9, variance=10)

    header = (
        f"{'Pay ID':<{col_w['pay_id']}}"
        f"{'Insurer':<{col_w['company']}}"
        f"{'Claim ID':<{col_w['claim']}}"
        f"{'CPT':<{col_w['code']}}"
        f"{'DOS':<{col_w['dos']}}"
        f"{'Billed':>{col_w['billed']}}"
        f"{'Contracted':>{col_w['contracted']}}"
        f"{'Paid':>{col_w['paid']}}"
        f"{'Variance':>{col_w['variance']}}"
        f"  Status"
    )
    sep = "-" * len(header)
    print()
    print(bold(header))
    print(sep)

    for r in results:
        company     = r["insurance_company"][:col_w["company"] - 1]
        claim       = r["claim_id"][:col_w["claim"] - 1]
        var_str     = _fmt_dollar(r["variance"])
        row = (
            f"{r['payment_id']:<{col_w['pay_id']}}"
            f"{company:<{col_w['company']}}"
            f"{claim:<{col_w['claim']}}"
            f"{r['procedure_code']:<{col_w['code']}}"
            f"{r['date_of_service']:<{col_w['dos']}}"
            f"{_fmt_dollar(r['billed_amount']):>{col_w['billed']}}"
            f"{_fmt_dollar(r['contracted_rate']):>{col_w['contracted']}}"
            f"{_fmt_dollar(r['paid_amount']):>{col_w['paid']}}"
            f"{var_str:>{col_w['variance']}}"
            f"  {_status_colored(r['status'])}"
        )
        print(row)
    print(sep)
    print()


def _print_underpayment_flags(results, min_dollar=None, min_pct=None):
    """Print a dedicated, prominently formatted section for underpayments.

    *results* should already be pre-filtered by _apply_underpayment_thresholds
    before being passed here; this function renders whatever it receives.
    min_dollar / min_pct are passed only for display in the header line.
    """
    underpaid = [r for r in results if r["status"] == "UNDERPAID"]
    if not underpaid:
        threshold_note = ""
        parts = []
        if min_dollar is not None:
            parts.append(f">${min_dollar:,.2f}")
        if min_pct is not None:
            parts.append(f">{min_pct:g}%")
        if parts:
            threshold_note = f" (threshold: {' and '.join(parts)})"
        print(green(f"No underpayments detected{threshold_note}."))
        return

    total_short = sum(abs(r["variance"]) for r in underpaid if r["variance"] is not None)

    threshold_parts = []
    if min_dollar is not None:
        threshold_parts.append(f"≥${min_dollar:,.2f} short")
    if min_pct is not None:
        threshold_parts.append(f"≥{min_pct:g}% short")
    threshold_label = f"  [thresholds: {', '.join(threshold_parts)}]" if threshold_parts else ""

    print(bold(red(
        f"*** UNDERPAYMENT ALERT — {len(underpaid)} claim(s) paid below contracted rate ***"
    )))
    print(bold(red(f"    Total amount short: {_fmt_dollar(total_short)}")) + threshold_label)
    print()

    for r in underpaid:
        short = abs(r["variance"])
        pct_short = (short / r["contracted_rate"] * 100) if r["contracted_rate"] else 0.0
        print(
            f"  {bold(r['payment_id'])}  |  {r['insurance_company']}"
            f"  |  CPT {r['procedure_code']}"
            + (f"  ({r['procedure_description']})" if r["procedure_description"] else "")
        )
        print(
            f"    Claim: {r['claim_id']}  |  DOS: {r['date_of_service']}"
            + (f"  |  Adj code: {r['adjustment_reason']}" if r["adjustment_reason"] else "")
        )
        print(
            f"    Contracted: {green(_fmt_dollar(r['contracted_rate']))}   "
            f"Paid: {red(_fmt_dollar(r['paid_amount']))}   "
            f"Short by: {bold(red(_fmt_dollar(short)))}  ({red(f'{pct_short:.1f}%')} under)"
        )
        print()


def _print_summary(results):
    total    = len(results)
    by_status  = defaultdict(list)
    by_company = defaultdict(lambda: defaultdict(float))

    for r in results:
        by_status[r["status"]].append(r)
        co = r["insurance_company"]
        by_company[co]["count"] += 1
        if r["variance"] is not None:
            if r["status"] == "UNDERPAID":
                by_company[co]["underpaid_count"] += 1
                by_company[co]["underpaid_total"] += abs(r["variance"])
            elif r["status"] == "OK":
                by_company[co]["ok"] += 1
            elif r["status"] == "NO CONTRACT":
                by_company[co]["no_contract"] += 1

    print(bold("=== Overall Status Breakdown ==="))
    for status, rows in sorted(by_status.items()):
        count    = len(rows)
        pct      = count / total * 100 if total else 0
        total_var = sum(abs(r["variance"]) for r in rows if r["variance"] is not None)
        label    = _status_colored(status)
        print(f"  {label:<25} {count:>4} claims ({pct:5.1f}%)   total variance: {_fmt_dollar(total_var)}")

    underpaid_rows   = by_status.get("UNDERPAID", [])
    total_underpaid  = sum(abs(r["variance"]) for r in underpaid_rows if r["variance"] is not None)
    print()
    if total_underpaid > 0:
        print(bold(red(f"  Total underpaid: {_fmt_dollar(total_underpaid)}")))
    else:
        print(bold(green("  No underpayments.")))
    print()

    print(bold("=== By Insurance Company ==="))
    hdr = f"  {'Company':<28} {'Claims':>6}  {'OK':>5}  {'Underpaid':>9}  {'$ Short':>12}  {'No Contract':>11}"
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    for company, stats in sorted(by_company.items()):
        short_str = _fmt_dollar(stats["underpaid_total"]) if stats["underpaid_total"] else _fmt_dollar(0.0)
        if stats["underpaid_total"] > 0:
            short_str = red(short_str)
        print(
            f"  {company:<28} "
            f"{int(stats['count']):>6}  "
            f"{int(stats['ok']):>5}  "
            f"{int(stats['underpaid_count']):>9}  "
            f"{short_str:>12}  "
            f"{int(stats['no_contract']):>11}"
        )
    print()

# ── Commands ─────────────────────────────────────────────────────────────────

def cmd_init(_args):
    """Create sample contracts.csv and bills.csv with realistic demo data."""
    if os.path.exists(CONTRACTS_FILE) or os.path.exists(BILLS_FILE):
        print(yellow("Data files already exist. Delete them manually to re-initialise."))
        return

    sample_contracts = [
        # BlueCross BlueShield
        {"insurance_company": "BlueCross BlueShield", "procedure_code": "99213",
         "procedure_description": "Office visit, est. patient – low complexity",
         "contracted_rate": "85.00", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "BlueCross BlueShield", "procedure_code": "99214",
         "procedure_description": "Office visit, est. patient – moderate complexity",
         "contracted_rate": "125.00", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "BlueCross BlueShield", "procedure_code": "93000",
         "procedure_description": "Electrocardiogram (ECG) with interpretation",
         "contracted_rate": "42.50", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "BlueCross BlueShield", "procedure_code": "71046",
         "procedure_description": "Chest X-ray, 2 views",
         "contracted_rate": "55.00", "effective_date": "2024-01-01", "expiration_date": ""},
        # Aetna
        {"insurance_company": "Aetna", "procedure_code": "99213",
         "procedure_description": "Office visit, est. patient – low complexity",
         "contracted_rate": "82.00", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "Aetna", "procedure_code": "99214",
         "procedure_description": "Office visit, est. patient – moderate complexity",
         "contracted_rate": "120.00", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "Aetna", "procedure_code": "93000",
         "procedure_description": "Electrocardiogram (ECG) with interpretation",
         "contracted_rate": "40.00", "effective_date": "2024-01-01", "expiration_date": ""},
        # United Healthcare
        {"insurance_company": "United Healthcare", "procedure_code": "99213",
         "procedure_description": "Office visit, est. patient – low complexity",
         "contracted_rate": "88.00", "effective_date": "2024-03-01", "expiration_date": ""},
        {"insurance_company": "United Healthcare", "procedure_code": "99214",
         "procedure_description": "Office visit, est. patient – moderate complexity",
         "contracted_rate": "130.00", "effective_date": "2024-03-01", "expiration_date": ""},
        {"insurance_company": "United Healthcare", "procedure_code": "99215",
         "procedure_description": "Office visit, est. patient – high complexity",
         "contracted_rate": "175.00", "effective_date": "2024-03-01", "expiration_date": ""},
        # Cigna
        {"insurance_company": "Cigna", "procedure_code": "99213",
         "procedure_description": "Office visit, est. patient – low complexity",
         "contracted_rate": "80.00", "effective_date": "2024-01-01", "expiration_date": ""},
        {"insurance_company": "Cigna", "procedure_code": "71046",
         "procedure_description": "Chest X-ray, 2 views",
         "contracted_rate": "52.00", "effective_date": "2024-01-01", "expiration_date": ""},
    ]

    sample_bills = [
        # BlueCross BlueShield — OK, underpaid, overpaid
        {"payment_id": "PMT-001", "insurance_company": "BlueCross BlueShield",
         "claim_id": "BCB-20240115-001", "patient_id": "PT-1001",
         "procedure_code": "99213", "date_of_service": "2024-01-15",
         "billed_amount": "150.00", "paid_amount": "85.00",
         "payment_date": "2024-02-05", "adjustment_reason": ""},
        {"payment_id": "PMT-002", "insurance_company": "BlueCross BlueShield",
         "claim_id": "BCB-20240118-002", "patient_id": "PT-1002",
         "procedure_code": "99214", "date_of_service": "2024-01-18",
         "billed_amount": "200.00", "paid_amount": "110.00",
         "payment_date": "2024-02-08", "adjustment_reason": "CO-45"},
        {"payment_id": "PMT-003", "insurance_company": "BlueCross BlueShield",
         "claim_id": "BCB-20240120-003", "patient_id": "PT-1003",
         "procedure_code": "93000", "date_of_service": "2024-01-20",
         "billed_amount": "80.00", "paid_amount": "42.50",
         "payment_date": "2024-02-10", "adjustment_reason": ""},
        {"payment_id": "PMT-004", "insurance_company": "BlueCross BlueShield",
         "claim_id": "BCB-20240125-004", "patient_id": "PT-1004",
         "procedure_code": "71046", "date_of_service": "2024-01-25",
         "billed_amount": "120.00", "paid_amount": "60.00",
         "payment_date": "2024-02-15", "adjustment_reason": ""},
        # Aetna
        {"payment_id": "PMT-005", "insurance_company": "Aetna",
         "claim_id": "AET-20240210-001", "patient_id": "PT-2001",
         "procedure_code": "99213", "date_of_service": "2024-02-10",
         "billed_amount": "150.00", "paid_amount": "82.00",
         "payment_date": "2024-03-01", "adjustment_reason": ""},
        {"payment_id": "PMT-006", "insurance_company": "Aetna",
         "claim_id": "AET-20240214-002", "patient_id": "PT-2002",
         "procedure_code": "99214", "date_of_service": "2024-02-14",
         "billed_amount": "200.00", "paid_amount": "95.00",
         "payment_date": "2024-03-05", "adjustment_reason": "CO-45"},
        {"payment_id": "PMT-007", "insurance_company": "Aetna",
         "claim_id": "AET-20240220-003", "patient_id": "PT-2003",
         "procedure_code": "93000", "date_of_service": "2024-02-20",
         "billed_amount": "80.00", "paid_amount": "40.00",
         "payment_date": "2024-03-10", "adjustment_reason": ""},
        # United Healthcare
        {"payment_id": "PMT-008", "insurance_company": "United Healthcare",
         "claim_id": "UHC-20240305-001", "patient_id": "PT-3001",
         "procedure_code": "99214", "date_of_service": "2024-03-05",
         "billed_amount": "200.00", "paid_amount": "130.00",
         "payment_date": "2024-03-25", "adjustment_reason": ""},
        {"payment_id": "PMT-009", "insurance_company": "United Healthcare",
         "claim_id": "UHC-20240310-002", "patient_id": "PT-3002",
         "procedure_code": "99215", "date_of_service": "2024-03-10",
         "billed_amount": "250.00", "paid_amount": "160.00",
         "payment_date": "2024-03-30", "adjustment_reason": "CO-45"},
        {"payment_id": "PMT-010", "insurance_company": "United Healthcare",
         "claim_id": "UHC-20240315-003", "patient_id": "PT-3003",
         "procedure_code": "99213", "date_of_service": "2024-03-15",
         "billed_amount": "150.00", "paid_amount": "88.00",
         "payment_date": "2024-04-05", "adjustment_reason": ""},
        # Cigna
        {"payment_id": "PMT-011", "insurance_company": "Cigna",
         "claim_id": "CGN-20240401-001", "patient_id": "PT-4001",
         "procedure_code": "99213", "date_of_service": "2024-04-01",
         "billed_amount": "150.00", "paid_amount": "75.00",
         "payment_date": "2024-04-22", "adjustment_reason": "CO-45"},
        {"payment_id": "PMT-012", "insurance_company": "Cigna",
         "claim_id": "CGN-20240408-002", "patient_id": "PT-4002",
         "procedure_code": "71046", "date_of_service": "2024-04-08",
         "billed_amount": "120.00", "paid_amount": "52.00",
         "payment_date": "2024-04-28", "adjustment_reason": ""},
        # No-contract example (Humana not in contracts)
        {"payment_id": "PMT-013", "insurance_company": "Humana",
         "claim_id": "HMN-20240412-001", "patient_id": "PT-5001",
         "procedure_code": "99214", "date_of_service": "2024-04-12",
         "billed_amount": "200.00", "paid_amount": "105.00",
         "payment_date": "2024-05-02", "adjustment_reason": "CO-45"},
    ]

    _write_csv(CONTRACTS_FILE, CONTRACTS_FIELDS, sample_contracts)
    _write_csv(BILLS_FILE,     BILLS_FIELDS,     sample_bills)
    print(green("Sample files created:"))
    print(f"  {CONTRACTS_FILE}")
    print(f"  {BILLS_FILE}")
    print(f"\nEdit these files with your actual data, then run:")
    print(f"  {bold('python insurance_payment_verifier.py compare')}")


def cmd_import_contracts(args):
    """Import contract rates from a user-supplied CSV file."""
    src = args.file
    if not os.path.exists(src):
        print(red(f"File not found: {src}"))
        sys.exit(1)

    src_fields, raw_rows = _read_raw_csv(src)
    auto_map = _map_columns(src_fields, _CONTRACT_ALIASES, CONTRACTS_FIELDS)

    print(f"\nSource file: {src}  ({len(raw_rows)} rows)")
    print("Auto-detected column mapping:")
    for s, d in auto_map.items():
        print(f"  {s!r}  →  {d!r}")

    if not args.yes:
        # Prompt for unmapped required fields
        required = ["insurance_company", "procedure_code", "contracted_rate"]
        missing  = [f for f in required if f not in auto_map.values()]
        if missing:
            print(yellow(f"\nRequired fields not yet mapped: {', '.join(missing)}"))
            auto_map = _prompt_manual_mapping(src_fields, CONTRACTS_FIELDS, auto_map)

        confirm = input("\nProceed with import? [Y/n]: ").strip().lower()
        if confirm not in ("", "y", "yes"):
            print("Import cancelled.")
            return

    mapped_rows = _apply_mapping(raw_rows, auto_map)
    # Fill missing optional fields
    for row in mapped_rows:
        for f in CONTRACTS_FIELDS:
            row.setdefault(f, "")

    added, updated = _merge_into_file(
        CONTRACTS_FILE, CONTRACTS_FIELDS, mapped_rows,
        key_fields=["insurance_company", "procedure_code"]
    )
    print(green(f"Import complete: {added} added, {updated} updated → {CONTRACTS_FILE}"))


def cmd_import_bills(args):
    """Import payment/bill records from a user-supplied CSV file."""
    src = args.file
    if not os.path.exists(src):
        print(red(f"File not found: {src}"))
        sys.exit(1)

    src_fields, raw_rows = _read_raw_csv(src)
    auto_map = _map_columns(src_fields, _BILL_ALIASES, BILLS_FIELDS)

    print(f"\nSource file: {src}  ({len(raw_rows)} rows)")
    print("Auto-detected column mapping:")
    for s, d in auto_map.items():
        print(f"  {s!r}  →  {d!r}")

    if not args.yes:
        required = ["insurance_company", "procedure_code", "paid_amount"]
        missing  = [f for f in required if f not in auto_map.values()]
        if missing:
            print(yellow(f"\nRequired fields not yet mapped: {', '.join(missing)}"))
            auto_map = _prompt_manual_mapping(src_fields, BILLS_FIELDS, auto_map)

        confirm = input("\nProceed with import? [Y/n]: ").strip().lower()
        if confirm not in ("", "y", "yes"):
            print("Import cancelled.")
            return

    mapped_rows = _apply_mapping(raw_rows, auto_map)

    # Auto-assign payment IDs for rows that lack one
    existing_ids = set()
    if os.path.exists(BILLS_FILE):
        existing = _read_csv(BILLS_FILE, [], allow_missing=True)
        existing_ids = {r.get("payment_id", "") for r in existing}

    counter = 1
    for row in mapped_rows:
        row.setdefault("payment_id", "")
        if not row["payment_id"]:
            while f"PMT-{counter:04d}" in existing_ids:
                counter += 1
            row["payment_id"] = f"PMT-{counter:04d}"
            existing_ids.add(row["payment_id"])
            counter += 1
        for f in BILLS_FIELDS:
            row.setdefault(f, "")

    added, updated = _merge_into_file(
        BILLS_FILE, BILLS_FIELDS, mapped_rows,
        key_fields=["payment_id"]
    )
    print(green(f"Import complete: {added} added, {updated} updated → {BILLS_FILE}"))


def cmd_compare(args):
    """Full comparison report with underpayment alerts."""
    contracts = _read_csv(CONTRACTS_FILE, CONTRACTS_FIELDS)
    bills     = _read_csv(BILLS_FILE,     BILLS_FIELDS)

    if not contracts:
        print(yellow("No contracts found. Import contracts first."))
        return
    if not bills:
        print(yellow("No bills found. Import bills first."))
        return

    lookup  = _build_contract_lookup(contracts)
    results = _compare(bills, lookup)

    min_dollar = args.min_shortfall
    min_pct    = args.min_shortfall_pct

    # Standard row-level filters
    if args.company:
        results = [r for r in results if args.company.lower() in r["insurance_company"].lower()]
    if args.status:
        results = [r for r in results if r["status"] == args.status.upper()]

    # --underpaid narrows the table to threshold-passing underpayments only
    if args.underpaid:
        results = _apply_underpayment_thresholds(results, min_dollar, min_pct)

    if not results:
        print(yellow("No results match the specified filters."))
        return

    # Build threshold label for the header
    threshold_parts = []
    if min_dollar is not None:
        threshold_parts.append(f"≥${min_dollar:,.2f}")
    if min_pct is not None:
        threshold_parts.append(f"≥{min_pct:g}% of contracted rate")
    threshold_label = "  [underpayment threshold: " + " and ".join(threshold_parts) + "]" \
                      if threshold_parts else ""

    print(bold(f"\nInsurance payment verification v1"))
    print(f"Generated  : {date.today()}")
    print(f"Contracts  : {CONTRACTS_FILE}  ({len(contracts)} rates)")
    print(f"Bills      : {BILLS_FILE}  ({len(bills)} records)")
    print(f"Tolerance  : ±${TOLERANCE:.2f}")
    if threshold_label:
        print(f"Underpayment filter:{threshold_label}")
    print(f"Claims shown: {len(results)}")

    _print_results_table(results)
    print(bold("=== Underpayment Flags ==="))
    # For the flags section, always apply thresholds (even without --underpaid)
    flagged = _apply_underpayment_thresholds(results, min_dollar, min_pct)
    _print_underpayment_flags(flagged, min_dollar, min_pct)
    _print_summary(results)


def cmd_summary(args):
    """High-level statistics only."""
    contracts = _read_csv(CONTRACTS_FILE, CONTRACTS_FIELDS)
    bills     = _read_csv(BILLS_FILE,     BILLS_FIELDS)
    lookup    = _build_contract_lookup(contracts)
    results   = _compare(bills, lookup)

    min_dollar = args.min_shortfall
    min_pct    = args.min_shortfall_pct

    if min_dollar is not None or min_pct is not None:
        # Keep non-underpaid rows as-is; drop underpaid rows that don't clear thresholds.
        passing_ids = {id(r) for r in _apply_underpayment_thresholds(results, min_dollar, min_pct)}
        results = [r for r in results if r["status"] != "UNDERPAID" or id(r) in passing_ids]
        parts = []
        if min_dollar is not None:
            parts.append(f"≥${min_dollar:,.2f} short")
        if min_pct is not None:
            parts.append(f"≥{min_pct:g}% short")
        print(yellow(f"Underpayment filter active: {', '.join(parts)}"))

    _print_summary(results)


def cmd_export(args):
    """Export full comparison to CSV."""
    contracts = _read_csv(CONTRACTS_FILE, CONTRACTS_FIELDS)
    bills     = _read_csv(BILLS_FILE,     BILLS_FIELDS)
    lookup    = _build_contract_lookup(contracts)
    results   = _compare(bills, lookup)

    min_dollar = args.min_shortfall
    min_pct    = args.min_shortfall_pct

    if args.underpaid:
        results = _apply_underpayment_thresholds(results, min_dollar, min_pct)

    out = args.output or f"discrepancy_report_{date.today()}.csv"
    export_fields = [
        "payment_id", "insurance_company", "claim_id", "patient_id",
        "procedure_code", "procedure_description", "date_of_service",
        "billed_amount", "contracted_rate", "paid_amount", "variance",
        "status", "adjustment_reason",
    ]
    _write_csv(out, export_fields, results)
    print(green(f"Report exported → {out}  ({len(results)} rows)"))


def cmd_add_contract(_args):
    """Interactively add a single contract rate."""
    print(bold("\nAdd New Contract Rate"))
    print("(Ctrl+C to cancel)\n")
    try:
        row = {}
        row["insurance_company"]     = input("Insurance company            : ").strip()
        row["procedure_code"]        = input("Procedure/CPT code           : ").strip()
        row["procedure_description"] = input("Procedure description        : ").strip()
        row["contracted_rate"]       = input("Contracted rate ($)          : ").strip()
        row["effective_date"]        = input("Effective date (YYYY-MM-DD)  : ").strip()
        row["expiration_date"]       = input("Expiration date (blank=open) : ").strip()
        try:
            float(row["contracted_rate"])
        except ValueError:
            print(red("contracted_rate must be a number.")); return

        _append_row(CONTRACTS_FILE, CONTRACTS_FIELDS, row)
        print(green(f"\nSaved → {CONTRACTS_FILE}"))
    except KeyboardInterrupt:
        print("\nCancelled.")


def cmd_add_bill(_args):
    """Interactively add a single payment/bill record."""
    print(bold("\nAdd New Payment Record"))
    print("(Ctrl+C to cancel)\n")

    next_id = "PMT-0001"
    if os.path.exists(BILLS_FILE):
        existing = _read_csv(BILLS_FILE, [], allow_missing=True)
        nums = []
        for r in existing:
            pid = r.get("payment_id", "")
            try:
                nums.append(int(pid.split("-")[1]))
            except (IndexError, ValueError):
                pass
        if nums:
            next_id = f"PMT-{max(nums)+1:04d}"

    try:
        row = {}
        row["payment_id"]        = input(f"Payment ID [{next_id}]          : ").strip() or next_id
        row["insurance_company"] = input("Insurance company            : ").strip()
        row["claim_id"]          = input("Claim ID / EOB number        : ").strip()
        row["patient_id"]        = input("Patient ID (internal ref)    : ").strip()
        row["procedure_code"]    = input("Procedure/CPT code           : ").strip()
        row["date_of_service"]   = input("Date of service (YYYY-MM-DD) : ").strip()
        row["billed_amount"]     = input("Amount billed ($)            : ").strip()
        row["paid_amount"]       = input("Amount paid ($)              : ").strip()
        row["payment_date"]      = input("Payment date (YYYY-MM-DD)    : ").strip()
        row["adjustment_reason"] = input("Adjustment/denial code       : ").strip()

        for field in ("billed_amount", "paid_amount"):
            try:
                float(row[field])
            except ValueError:
                print(red(f"{field} must be a number.")); return

        _append_row(BILLS_FILE, BILLS_FIELDS, row)
        print(green(f"\nSaved → {BILLS_FILE}"))
    except KeyboardInterrupt:
        print("\nCancelled.")


def cmd_list_contracts(_args):
    """Print all stored contract rates."""
    rows = _read_csv(CONTRACTS_FILE, CONTRACTS_FIELDS)
    if not rows:
        print("No contracts found.")
        return
    print(bold(f"\n{'Company':<26} {'CPT':<8} {'Rate':>8}  {'Effective':<12} {'Expires':<12}  Description"))
    print("-" * 100)
    for r in sorted(rows, key=lambda x: (x["insurance_company"], x["procedure_code"])):
        try:
            rate_str = f"${float(r['contracted_rate']):,.2f}"
        except (ValueError, TypeError):
            rate_str = r["contracted_rate"]
        print(
            f"{r['insurance_company']:<26} "
            f"{r['procedure_code']:<8} "
            f"{rate_str:>8}  "
            f"{r['effective_date']:<12} "
            f"{r['expiration_date'] or 'open':<12}  "
            f"{r['procedure_description']}"
        )
    print(f"\n{len(rows)} contract rate(s) total.\n")


def cmd_list_bills(_args):
    """Print all stored bill/payment records."""
    rows = _read_csv(BILLS_FILE, BILLS_FIELDS)
    if not rows:
        print("No bills found.")
        return
    print(bold(f"\n{'ID':<10} {'Company':<22} {'CPT':<7} {'DOS':<12} {'Billed':>8} {'Paid':>8}  Claim"))
    print("-" * 90)
    for r in rows:
        try:
            billed = f"${float(r['billed_amount']):,.2f}"
        except (ValueError, TypeError):
            billed = r["billed_amount"]
        try:
            paid = f"${float(r['paid_amount']):,.2f}"
        except (ValueError, TypeError):
            paid = r["paid_amount"]
        print(
            f"{r['payment_id']:<10} "
            f"{r['insurance_company']:<22} "
            f"{r['procedure_code']:<7} "
            f"{r['date_of_service']:<12} "
            f"{billed:>8} "
            f"{paid:>8}  "
            f"{r['claim_id']}"
        )
    print(f"\n{len(rows)} bill record(s) total.\n")

# ── Argument parser ───────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="insurance_payment_verifier.py",
        description="Compare insurance payments against contracted rates.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # First-time setup
  python insurance_payment_verifier.py init

  # Import your own files
  python insurance_payment_verifier.py import-contracts my_contracts.csv
  python insurance_payment_verifier.py import-bills my_eob_export.csv

  # Run comparison
  python insurance_payment_verifier.py compare
  python insurance_payment_verifier.py compare --underpaid
  python insurance_payment_verifier.py compare --company Aetna

  # Underpayment threshold filters
  python insurance_payment_verifier.py compare --min-shortfall 10
  python insurance_payment_verifier.py compare --min-shortfall-pct 5
  python insurance_payment_verifier.py compare --underpaid --min-shortfall 20 --min-shortfall-pct 10

  # Summary and export
  python insurance_payment_verifier.py summary
  python insurance_payment_verifier.py summary --min-shortfall-pct 5
  python insurance_payment_verifier.py export --underpaid
  python insurance_payment_verifier.py export --underpaid --min-shortfall 15 --output appeals.csv

  # Browse stored data
  python insurance_payment_verifier.py list-contracts
  python insurance_payment_verifier.py list-bills

  # Add records manually
  python insurance_payment_verifier.py add-contract
  python insurance_payment_verifier.py add-bill
""",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    sub.add_parser("init", help="Create sample contracts.csv and bills.csv")

    # import-contracts
    p_ic = sub.add_parser("import-contracts", help="Import contract rates from a CSV file")
    p_ic.add_argument("file", help="Path to the CSV file to import")
    p_ic.add_argument("-y", "--yes", action="store_true",
                      help="Skip confirmation prompts")

    # import-bills
    p_ib = sub.add_parser("import-bills", help="Import payment/bill records from a CSV file")
    p_ib.add_argument("file", help="Path to the CSV file to import")
    p_ib.add_argument("-y", "--yes", action="store_true",
                      help="Skip confirmation prompts")

    # compare
    p_cmp = sub.add_parser("compare", help="Run full comparison report")
    p_cmp.add_argument("--company",   metavar="NAME",
                        help="Filter by insurer name (partial match)")
    p_cmp.add_argument("--status",    metavar="STATUS",
                        choices=["OK", "UNDERPAID", "OVERPAID", "NO CONTRACT"],
                        help="Filter by payment status")
    p_cmp.add_argument("--underpaid", action="store_true",
                        help="Show only underpaid claims (respects threshold filters)")
    p_cmp.add_argument("--min-shortfall", metavar="AMOUNT", type=float, default=None,
                        help="Only flag underpayments short by at least $AMOUNT")
    p_cmp.add_argument("--min-shortfall-pct", metavar="PCT", type=float, default=None,
                        help="Only flag underpayments short by at least PCT%% of contracted rate")

    # summary
    p_sum = sub.add_parser("summary", help="High-level statistics by payer")
    p_sum.add_argument("--min-shortfall", metavar="AMOUNT", type=float, default=None,
                        help="Only count underpayments short by at least $AMOUNT")
    p_sum.add_argument("--min-shortfall-pct", metavar="PCT", type=float, default=None,
                        help="Only count underpayments short by at least PCT%% of contracted rate")

    # export
    p_ex = sub.add_parser("export", help="Export comparison report to CSV")
    p_ex.add_argument("--output",   "-o", metavar="FILE")
    p_ex.add_argument("--underpaid", action="store_true",
                      help="Export only underpaid claims (respects threshold filters)")
    p_ex.add_argument("--min-shortfall", metavar="AMOUNT", type=float, default=None,
                      help="Only export underpayments short by at least $AMOUNT")
    p_ex.add_argument("--min-shortfall-pct", metavar="PCT", type=float, default=None,
                      help="Only export underpayments short by at least PCT%% of contracted rate")

    # list
    sub.add_parser("list-contracts", help="Print all stored contract rates")
    sub.add_parser("list-bills",     help="Print all stored bill/payment records")

    # add
    sub.add_parser("add-contract", help="Add a contract rate interactively")
    sub.add_parser("add-bill",     help="Add a payment record interactively")

    args = parser.parse_args()
    dispatch = {
        "init":             cmd_init,
        "import-contracts": cmd_import_contracts,
        "import-bills":     cmd_import_bills,
        "compare":          cmd_compare,
        "summary":          cmd_summary,
        "export":           cmd_export,
        "list-contracts":   cmd_list_contracts,
        "list-bills":       cmd_list_bills,
        "add-contract":     cmd_add_contract,
        "add-bill":         cmd_add_bill,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
