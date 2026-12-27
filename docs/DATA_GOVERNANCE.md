# Maseru Pulse — Data Governance

**Version:** 1.0.0 · **Policy endpoint:** `GET /api/v1/governance/policy` · **Settings:** `config/pulse.toml`

This document describes the defaults implemented in this repository. An operator deploying
Maseru Pulse on real data must still establish its own lawful basis, retention decisions and
DPIA (or local equivalent). The demo evidence in `demo/` is synthetic.

---

## 1. Principles

1. **Source data is immutable.** Evidence directories and any market database are never modified. Pulse copies, archives and reads.
2. **Evidence before claims.** A number may only be stated at the strength its evidence supports, with its basis and sample size attached.
3. **Aggregates only outward.** No row-level transaction record leaves the store through the API, dashboard, MWEP output or report.
4. **Small cells are hidden.** k-anonymity floor k ≥ 10 with complementary suppression wherever a count or amount could identify an individual or a single transaction.
5. **Asking prices are not sale prices.** The optional market rail describes public asking prices; every output says so.
6. **Human approval before external release.** Technical gates do not replace an accountable decision.
7. **Nothing hidden.** Failed controls, stale data, parity mismatches and missing documentation are reported, not smoothed over.

## 2. Data classification

| Class | Examples | Store location | Handling |
|---|---|---|---|
| Public | Brand name, published output | `docs/`, released briefs | free to share |
| Internal | Master report, control findings, integrity detail | `reports/master`, `data/` | internal use |
| Client | Client event report, exhibits | `reports/<event>/` | release to the named client by the operator |
| Confidential | Raw evidence CSVs, `data/pulse.db`, `data/raw/` | git-ignored | never committed; archive with checksum |
| Personal (avoided) | Guest names, phone numbers, e-mails in free text | not intentionally collected | redacted at capture, scanned by I15 and `governance.scan_event` |
| Restricted | API tokens, third-party credentials | outside the repo | never read by Pulse, never logged |

## 3. Personal data

- **What is collected:** receipt number, register, timestamps, amounts, tender label, staff reference (a code, not a name), optional free-text order label, optional customer id when the POS supplied one.
- **Direct identifiers are not stored by design:** `policy.pii.stored_direct_identifiers == []`.
- **Free text:** `receipts.order_ref` may contain anything a cashier typed. Pulse Capture redacts phone and e-mail patterns (`governance.redact_text` → `[redacted]`) before insert. Imported evidence is scanned and the I15 finding reports hits.
- **Staff references** are pseudonymous codes supplied by the POS and are excluded from every MWEP aggregate (`excluded_dimensions`).
- **Customer ids** are stored when the POS supplies them, are never exposed by the API, and are excluded from MWEP.
- **Reports** aggregate; internal exhibits containing receipt numbers or staff refs are classified client/internal and are not public documents.

## 4. k-anonymity and cell suppression

- Applies to MWEP value bands and tender mix per event, and to any grouped count published externally.
- A cell with `n < k` (k = `gates.k_anonymity`, default 10) is replaced by `suppressed`; numeric fields become `null`; the reason is recorded.
- **Complementary suppression:** if exactly one cell is suppressed, the smallest published cell is also suppressed so the hidden value cannot be derived by subtraction (`bands.apply_suppression`).
- If an event has fewer than k sales receipts, the receipt count itself is masked (`receipts_count_suppressed`) and all tender/band cells are suppressed.
- Market cells use a related rule on the observation side: `n < gates.min_cell` (10) suppressed, `confidence < gates.min_confidence` (40) put on hold, `at_gate` flagged when within reach.

## 5. Optional market rail

- **Access:** read-only SQLite URI (`mode=ro`); the file is never written.
- **Basis:** asking prices from public market-group posts, deduplicated. Outputs always label the basis as asking prices.
- **Dedupe:** normalised product signature, chronological order; reposts within `gates.dedupe_tolerance` (5%) of the running anchor are collapsed. The kept-row count is stored on the snapshot.
- **Parity:** if the configured market database exposes its own deduped count, Pulse compares its re-run and stores the result on the snapshot (`parity_ok`), shown wherever the market index is shown. A mismatch is reported, never corrected silently.
- **Freshness:** `freshness_days` is recomputed at each generation; above `freshness.market_max_age_days` (14) the snapshot is stale and marked so in the API, dashboard and outputs.
- **When no database is configured** (default), a synthetic seed snapshot is used. The seed is explicitly marked as synthetic.

## 6. Claim firewall

Generated external-facing copy is scanned for forbidden phrases (`config/pulse.toml` `[claims]`): `predicts the economy`, `measures inflation`, `official statistic`, `authoritative measurement`, `guaranteed`, `causal`, `transaction prices`.

- `mwep.build_mwep` renders the Markdown brief, runs `governance.check_claim` and raises if any phrase appears; nothing is written.
- `governance.check_claim(text, settings)` is the single function used by tests and builders.
- The MWEP interpretation-limits block states positively what the brief is and is not: directional pilot signal, not a national statistical release, not an authoritative count, no cause and effect, no prior-period comparison implied.

## 7. Approvals and release

| Product | Classification | Gate |
|---|---|---|
| Event report (client) | CLIENT | Prepared by the operator for the named client; control findings withheld from the client copy |
| Event report (internal) / master report | INTERNAL | Internal record |
| Market index | INTERNAL / PARTNER | Asking-price basis, freshness and parity always shown |
| MWEP brief | CLIENT → PUBLIC | Requires an `approved` row in `approvals` (product_type `mwep`) before external release; otherwise **pilot only** |

Workflow: `pulse approval request --type mwep --ref <period> --classification CLIENT` → principal decides with `pulse approval decide --id N --decision approved --by <name> --note <reason>`. Every request and decision appends to the audit chain. The API, MWEP payload and master report read the approval state.

## 8. Audit chain and lineage

- **Audit log:** append-only; each row stores `prev_hash` and `entry_hash` over the canonical row content. `db.audit_chain` recomputes the chain and reports `{valid, entries, head}`. Exposed at `/health`, `/api/v1/meta`, `/api/v1/lineage` and the dashboard. Any tampering breaks the chain visibly.
- **Lineage:** every derived artefact (market snapshot, MWEP output, report run, indicator snapshot) records `output_type`, `output_ref`, `pipeline` (`module.function@version`), `inputs_json` (type, ref, rows, checksum), `output_sha256` and `git_commit`.
- **Digests:** the MWEP payload digest is the SHA-256 of the canonical JSON (sorted keys, indent 2) of the payload **excluding** `payload_sha256`; the stored JSON and Markdown brief both carry the digest.

## 9. Retention

| Artefact | Window | Setting |
|---|---|---|
| Raw evidence archives (`data/raw/`) | 730 days | `retention.raw_extract_days` |
| Reports (`reports/`) | 730 days | `retention.report_days` |
| Store (`data/pulse.db`) | rebuildable; local | — |
| Audit log and lineage | permanent (append-only) | — |

`GET /api/v1/governance/retention` lists the windows and the current artefacts.

## 10. Roles (operational convention)

| Role | May |
|---|---|
| Operator | import evidence, run `update`, build reports, capture sales/shifts, sync market snapshot |
| Reviewer / principal | run integrity, read all outputs, request and decide approvals |
| Engineer | change code/schema/config with tests; never edit evidence or the market database |
| Client | receive the client report and exhibits; no direct access to the store |

All actors are recorded in `audit_log.actor`.

## 11. Prohibited actions

- Editing source evidence directories or the market database.
- Committing `data/`, raw archives, `.env`, API tokens or database files.
- Lowering the confidence/k gates to force data through.
- Releasing a market cell below the gate or an unapproved MWEP brief.
- Writing a claim listed in the claim firewall, or presenting asking prices as sale prices.
- Presenting a pilot aggregate as an official statistic.

## 12. Mapping to GDPR-style principles (for deployers)

| Principle | How the code supports it |
|---|---|
| Lawfulness, fairness, transparency | written policy endpoint and governance doc; every output states basis and limits |
| Purpose limitation | events are imported for a stated report; market data is read-only context |
| Data minimisation | no customer names/phones/e-mails stored; staff are pseudonymous refs; free text redacted |
| Accuracy | weighted integrity engine (I1–I15) exposes gaps rather than hiding them |
| Storage limitation | retention windows in `config/pulse.toml`; retention endpoint lists eligible artefacts |
| Integrity & confidentiality | local-only binding by default, hash-linked audit chain, checksummmed raw archives |
| Accountability | lineage records, approval records, named actor in the audit log |

This mapping is technical support, not legal advice. A deployer processing real personal data
must run its own assessment under the applicable law (for example Lesotho's Data Protection
Act 2012 or the EU GDPR).
