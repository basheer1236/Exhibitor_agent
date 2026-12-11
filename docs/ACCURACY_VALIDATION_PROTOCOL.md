# Agent 1 — Large-Directory Manual Accuracy Validation Protocol

**Status:** `UNVERIFIED` (ground-truth human annotations have not yet been supplied).

## 1. Sampling Procedure (50–100 Exhibitors)

1. Run Agent 1 cleanly against a target directory (save export JSON `<job_id>.json`).
2. Draw a **uniform random sample** of $n = 50$ to $100$ records from the combined candidate pool (`KEEP` + `REVIEW` + `REJECT` or source pages) using a fixed random seed (e.g., `random.Random(42).sample(...)`) so results are reproducible.
3. For recall estimation, independently record all genuine exhibitors visible across $k$ randomly sampled directory pages (e.g., 5 pages × 20 exhibitors = 100 reference exhibitors).

## 2. Manual Annotation Template

For each sampled record, a human reviewer opens the official directory page/card and records:

| Column | Description | Allowed Values |
|---|---|---|
| `sample_id` | Sequential sample row ID | `1..100` |
| `company_name_extracted` | Extracted `company_name` | string |
| `actual_exhibitor_name` | Ground-truth exhibitor name on site | string or `NON_EXHIBITOR` |
| `predicted_action` | Agent 1 classifier decision | `KEEP` / `REVIEW` / `REJECT` |
| `is_true_exhibitor` | Whether entity is a genuine exhibitor | `true` / `false` |
| `booth_match` | Extracted `booth` matches live directory | `match` / `mismatch` / `missing` / `na` |
| `website_match` | Extracted `website` matches official company URL | `match` / `mismatch` / `missing` / `na` |
| `email_match` | Extracted `email` matches live directory | `match` / `mismatch` / `missing` / `na` |
| `phone_match` | Extracted `phone` matches live directory | `match` / `mismatch` / `missing` / `na` |
| `failure_note` | Root cause if FP/FN or field error | string |

## 3. Metric Definitions & Acceptance Targets

- **KEEP Precision:** $\frac{\text{TP}_{\text{KEEP}}}{\text{TP}_{\text{KEEP}} + \text{FP}_{\text{KEEP}}}$ — Target: **$\ge 95\%$**
- **Exhibitor Recall:** $\frac{\text{TP}_{\text{KEEP}}}{\text{Total True Exhibitors in Reference Sample}}$ — Target: **$\ge 90\%$**
- **F1 Score:** $\frac{2 \cdot \text{Precision} \cdot \text{Recall}}{\text{Precision} + \text{Recall}}$
- **Field Accuracy (per field):** $\frac{\text{Matches}}{\text{Records where field is exposed by source}}$
