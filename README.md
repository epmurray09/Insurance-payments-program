# Insurance Payment Verifier

A command-line tool for healthcare providers to compare actual payments received from insurance companies against contracted rates, and flag any underpayments.

## Requirements

- Python 3.7+
- No third-party packages required (standard library only)

## Quick Start

```bash
# 1. Generate sample data files to see how everything works
python insurance_payment_verifier.py init

# 2. Run the comparison report
python insurance_payment_verifier.py compare
```

## Workflow

### Step 1 — Load your contracts

Your contracts define what each insurance company has agreed to pay per procedure (CPT code).

**Option A: Import from a CSV file**
```bash
python insurance_payment_verifier.py import-contracts my_contracts.csv
```
The importer auto-detects common column name variations (`payer`, `carrier`, `cpt`, `allowed_amount`, etc.) and prompts you to map any unrecognised columns.

**Option B: Add rates manually**
```bash
python insurance_payment_verifier.py add-contract
```

**Option C: Edit `contracts.csv` directly**

| Column | Description |
|---|---|
| `insurance_company` | Payer name (must match exactly in bills) |
| `procedure_code` | CPT code (e.g. `99213`) |
| `procedure_description` | Human-readable service name |
| `contracted_rate` | Dollar amount the payer agreed to pay |
| `effective_date` | Contract start date (`YYYY-MM-DD`) |
| `expiration_date` | Contract end date (leave blank if open-ended) |

### Step 2 — Load your bills / EOBs

Bills are payment records — what you were actually paid per claim.

**Option A: Import from a CSV file (EOB export, practice management system, etc.)**
```bash
python insurance_payment_verifier.py import-bills eob_export.csv
```
The importer recognises many column name variants (`payer`, `claim_number`, `dos`, `billed`, `paid`, `remit_date`, etc.).

**Option B: Add records manually**
```bash
python insurance_payment_verifier.py add-bill
```

**Option C: Edit `bills.csv` directly**

| Column | Description |
|---|---|
| `payment_id` | Unique ID for this record (auto-assigned if blank) |
| `insurance_company` | Payer name (must match `contracts.csv`) |
| `claim_id` | Payer's claim / EOB reference number |
| `patient_id` | Internal patient identifier (optional) |
| `procedure_code` | CPT code |
| `date_of_service` | `YYYY-MM-DD` |
| `billed_amount` | Amount you billed |
| `paid_amount` | Amount actually paid by the insurer |
| `payment_date` | `YYYY-MM-DD` |
| `adjustment_reason` | Payer adjustment or denial code (e.g. `CO-45`) |

### Step 3 — Compare and flag underpayments

```bash
# Full report — all claims with underpayment alerts
python insurance_payment_verifier.py compare

# Show only underpaid claims
python insurance_payment_verifier.py compare --underpaid

# Filter by payer
python insurance_payment_verifier.py compare --company Aetna

# High-level summary only
python insurance_payment_verifier.py summary
```

### Step 4 — Export results

```bash
# Export full discrepancy report
python insurance_payment_verifier.py export

# Export only underpaid claims (for follow-up / appeals)
python insurance_payment_verifier.py export --underpaid --output underpaid_q1.csv
```

## Payment Statuses

| Status | Meaning |
|---|---|
| `OK` | Paid within $0.01 of the contracted rate |
| `UNDERPAID` | Paid **less** than contracted — flagged for follow-up |
| `OVERPAID` | Paid more than contracted |
| `NO CONTRACT` | No matching contract found for this payer + CPT combination |

## All Commands

```
init               Create sample contracts.csv and bills.csv
import-contracts   Import / merge contract rates from any CSV file
import-bills       Import / merge payment records from any CSV file
compare            Full comparison report with underpayment alerts
  --underpaid        Show only underpaid claims
  --company NAME     Filter by payer name (partial match)
  --status STATUS    Filter by status (OK / UNDERPAID / OVERPAID / NO CONTRACT)
summary            High-level statistics by payer
export             Export comparison to CSV
  --underpaid        Export only underpaid claims
  --output FILE      Specify output filename
list-contracts     Print all stored contract rates
list-bills         Print all stored payment records
add-contract       Add a contract rate interactively
add-bill           Add a payment record interactively
```

## Tips

- **Payer name matching is case-insensitive** but must otherwise match between `contracts.csv` and `bills.csv`. Use consistent names (e.g. always `"BlueCross BlueShield"`, not sometimes `"BCBS"`).
- When the same payer/CPT appears in contracts with **multiple effective dates**, the most recent rate is used.
- The `import-contracts` and `import-bills` commands **merge** into the existing data — duplicate keys are updated, new rows are appended. Running an import twice is safe.
- Exported CSVs include a `variance` column (`paid_amount − contracted_rate`) — negative values indicate underpayments.
