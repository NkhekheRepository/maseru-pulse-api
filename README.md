# Maseru Pulse API

**Read-only, aggregates-only transaction-intelligence API** for event commerce.
Built by [Nkhekhe Innovations](https://github.com/NkhekheRepository) in Maseru, Lesotho.

Maseru Pulse turns point-of-sale evidence from events and venues into verified, governed
intelligence: an integer-money transaction store, a weighted transaction-integrity engine,
indicator products with explicit coverage and confidence, an aggregate-only MWEP brief, and
a live dashboard. This repository is the public, self-contained engine and HTTP API, shipped
with a fully synthetic demo evidence pack so anyone can run it in a few commands.

[![CI](https://github.com/NkhekheRepository/maseru-pulse-api/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/NkhekheRepository/maseru-pulse-api/actions/workflows/ci.yml)
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/NkhekheRepository/maseru-pulse-api)

- **API reference (always-on):** https://nkhekherepository.github.io/maseru-pulse-api/
- **OpenAPI 3.1 spec:** [`docs/openapi.json`](docs/openapi.json) (also served at `/api/openapi.json`)
- **Interactive docs:** `/api/docs` (Swagger UI) on a running instance
- **License:** Apache-2.0

---

## Quickstart (local)

Requires Python 3.11+ (3.12 tested).

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"

pulse init
pulse import-evidence --event demo-weekend-2026-12 \
  --dir demo/evidence/demo-weekend-2026-12 \
  --name "Demo Weekend Showcase" --client "Demo Client" \
  --venue "Demo Venue, Maseru" --region Maseru --vat-rate 0 --closed

pulse integrity --event demo-weekend-2026-12
pulse mwep build --event demo-weekend-2026-12
pulse serve                        # http://127.0.0.1:8430/
```

| URL | What |
|---|---|
| `http://127.0.0.1:8430/` | Dashboard (portfolio KPIs, best-performing items, event table) |
| `http://127.0.0.1:8430/api/docs` | Swagger UI for every endpoint |
| `http://127.0.0.1:8430/api/openapi.json` | Machine-readable OpenAPI schema |
| `http://127.0.0.1:8430/health` | Health + audit-chain status |

Without installing the package: `PYTHONPATH=src python -X utf8 -m maseru_pulse <command>`
(PowerShell: `$env:PYTHONPATH="src"; python -X utf8 -m maseru_pulse <command>`).

### GitHub Codespaces

Click **Open in GitHub Codespaces** above (or `Code -> Codespaces -> Create codespace`). The
devcontainer installs the package, loads the demo evidence and starts `pulse serve` on
forwarded port **8430**.

---

## What the API exposes

Every endpoint is `GET`, read-only and aggregates-only. **No endpoint returns row-level
receipts, payments, staff or customer data.** Money values are integer **lisente**
(1 LSL = 100 lisente): `"gross_ls": 4654700` means **M46,547.00**.

| Method | Path | Returns |
|---|---|---|
| `GET` | `/health` | Status, version, schema version, audit-chain validity |
| `GET` | `/api/v1/meta` | Platform metadata, event count, latest MWEP period, audit chain, policy flag |
| `GET` | `/api/v1/events` | All events with KPIs and latest integrity score/grade |
| `GET` | `/api/v1/events/{event_id}` | One event: KPIs, registers, tenders, shifts, ingest runs |
| `GET` | `/api/v1/events/{event_id}/integrity` | Latest weighted integrity run (I1–I15 findings) |
| `GET` | `/api/v1/events/{event_id}/indicators` | Event indicator product (EP-01…), with basis, `n`, confidence |
| `GET` | `/api/v1/events/{event_id}/top-items?limit=10` | Best-performing items for one event (revenue, units, share) |
| `GET` | `/api/v1/top-items?limit=10` | Best-performing items across **all** events |
| `GET` | `/api/v1/indicators/latest` | Latest indicator runs (per event + MWEP index) |
| `GET` | `/api/v1/market/index` | Optional market-context index (asking prices, gated cells) |
| `GET` | `/api/v1/market/freshness` | Snapshot freshness against the configured maximum age |
| `GET` | `/api/v1/mwep/outputs` | Published MWEP briefs (period, contract version, SHA-256, status) |
| `GET` | `/api/v1/mwep/latest?period=YYYY-MM-DD[/YYYY-MM-DD]` | Latest (or selected) MWEP brief, k-anonymity suppressed |
| `GET` | `/api/v1/governance/policy` | Written privacy / aggregates-only policy |
| `GET` | `/api/v1/governance/retention` | Retention windows and eligible items |
| `GET` | `/api/v1/ontology` | Object types and relations of the store |
| `GET` | `/api/v1/lineage` | Provenance records (output SHA-256, inputs, checksums) |
| `GET` | `/api/v1/approvals` | Approval records for external releases |

See [`docs/API.md`](docs/API.md) for example responses and parameters, or the hosted
reference at https://nkhekherepository.github.io/maseru-pulse-api/.

### Example

```bash
curl http://127.0.0.1:8430/api/v1/events
curl "http://127.0.0.1:8430/api/v1/top-items?limit=5"
curl http://127.0.0.1:8430/api/v1/events/demo-weekend-2026-12/integrity
curl http://127.0.0.1:8430/api/v1/mwep/latest
```

---

## Governance and privacy by design

- **Aggregates only.** The API surface is aggregates-only; there is no row-level endpoint, and
  `POST/PUT/PATCH/DELETE` return `405`.
- **k-anonymity.** Published cells must meet `k >= 10` (configurable); smaller cells are
  suppressed and complementary suppression prevents recovering a lone suppressed cell.
- **Data minimisation.** No customer names, phone numbers or e-mail addresses are stored;
  free-text labels are scanned and redacted; staff are pseudonymous references only.
- **Provenance and accountability.** Every import is checksummed and archived; audit actions
  and audit chain are hash-linked; outputs carry SHA-256 digests and a lineage record; external
  publication requires an approval record.
- **GDPR / data-protection alignment.** Purpose limitation, minimisation, storage limitation
  (retention windows in `config/pulse.toml`), accuracy via integrity controls, integrity and
  confidentiality via local-only binding and audit chain, accountability via lineage and
  approvals. Operators deploying it on real data must establish their own lawful basis and
  complete a DPIA. See [`docs/DATA_GOVERNANCE.md`](docs/DATA_GOVERNANCE.md).
- **Claim firewall.** Generated external-facing copy is checked against forbidden
  over-claiming phrases (e.g. "official statistic", "predicts the economy").

---

## Demo data notice

Everything under `demo/` and `seed/market-snapshot.json` is **synthetic and fictional**:
invented items, prices, staff references and receipts generated for this repository, plus a
synthetic market snapshot. It does not describe any real event, client, market or person.
The real stores, client evidence and reports remain private to Nkhekhe Innovations.

## Repository layout

```
src/maseru_pulse/        engine + FastAPI app (api.py, integrity.py, importer.py, mwep.py, ...)
  templates/dashboard.html
schema/pulse.sql         SQLite schema
config/pulse.toml        configuration (tenders, gates, retention, claims)
demo/evidence/           synthetic demo evidence pack (E1–E5 CSVs)
seed/market-snapshot.json synthetic market-context seed
docs/                    OpenAPI spec, API reference, governance, hosted docs page
tests/                   pytest suite (money, capture lifecycle, API against demo data)
```

## Tests

```bash
pytest
```

16 tests cover money handling, the capture lifecycle (shift, sale, refund, close), and every
API endpoint against the synthetic demo evidence.

## Contributing / security

Issues and pull requests are welcome. Do not include real transaction, client or personal
data in issues, PRs or test fixtures — use synthetic data only. Please report security
concerns privately to the repository owner rather than in a public issue.

## License

Apache-2.0 © Nkhekhe Innovations. See [`LICENSE`](LICENSE).
