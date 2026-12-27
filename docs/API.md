# Maseru Pulse API — reference

Base URL (local): `http://127.0.0.1:8430`
OpenAPI spec: [`openapi.json`](openapi.json) · interactive: `/api/docs`

All endpoints are **`GET`**, **read-only**, **aggregates-only**. No endpoint returns row-level
receipts, payments, staff or customer data. Write verbs return `405 Method Not Allowed`.

Money values are integer **lisente** (1 LSL = 100 lisente): `"gross_ls": 4654700` = M46,547.00.

The examples below come from the synthetic demo evidence pack (`demo-weekend-2026-12`).

---

## `GET /health`

```json
{"status": "ok", "version": "1.0.0", "schema": "1.0", "audit_chain_valid": true, "at": "2026-12-27T14:00:02+00:00"}
```

## `GET /api/v1/meta`

```json
{"platform": "Maseru Pulse", "version": "1.0.0", "generated_at": "…", "events": 1,
 "market_snapshot_id": 1, "mwep_latest_period": "2026-12-19",
 "audit_chain": {"entries": 5, "valid": true, "broken_at": null, "head": "9f7ccd9c…", "last_at": "…"},
 "policy": "aggregates_only", "row_level_api": false}
```

## `GET /api/v1/events`

Returns every event with KPIs and the latest integrity summary.

```json
{"events": [{
  "id": "demo-weekend-2026-12", "name": "Demo Weekend Showcase", "client": "Demo Client",
  "venue": "Demo Venue, Maseru", "region": "Maseru", "status": "closed", "currency": "LSL",
  "starts_at_sast": "2026-12-19T15:05:00+02:00", "ends_at_sast": "2026-12-19T23:36:00+02:00",
  "kpis": {"gross_ls": 4654700, "refunds_ls": 196000, "net_ls": 4458700, "sales_count": 130,
           "refund_count": 2, "receipts_count": 132, "units": 452, "lines": 254, "avg_ticket_ls": 35805},
  "integrity": {"score": 73.1, "grade": "C", "ran_at": "…", "passed": 10, "warned": 2, "failed": 2}
}]}
```

KPI basis: `gross_ls` and `sales_count` use `SALE` receipts only; `refunds_ls` and
`refund_count` use `REFUND` receipts; `net_ls = gross − refunds`; `avg_ticket_ls = gross / sales_count`.

## `GET /api/v1/events/{event_id}`

One event with KPIs, integrity summary, `registers`, `tenders` (kind, collected-at-till,
requires-reconciliation), `shifts` and the five most recent `ingest` runs. `404` if unknown.

## `GET /api/v1/events/{event_id}/integrity`

Latest weighted integrity run: `score`, `grade` (A–D), counts and `findings[]`, each with
`id` (I1–I15), `title`, `status` (`PASS` / `WARN` / `FAIL` / `INFO`), `severity`, `weight`,
`detail`. `404` if integrity has not been run for the event.

## `GET /api/v1/events/{event_id}/indicators`

Event indicator product: `kpis`, `indicators[]` (id `EP-01…`, name, value, display, unit,
basis, `n`, confidence, freshness, classification) and summary blocks. `404` if unknown event.

## `GET /api/v1/events/{event_id}/top-items?limit=10`

Best-performing items for one event. `limit` is clamped to 1…50.

```json
{"event_id": "demo-weekend-2026-12", "total_revenue_ls": 4654700, "items": [
  {"sku": "CHAMP-750", "name": "Celebration Brut 750ml", "category": "Champagne",
   "units_sold": 28, "revenue_ls": 1820000, "share_pct": 39.1}]}
```

## `GET /api/v1/top-items?limit=10`

Best-performing items across **all** events, grouped by SKU.

```json
{"scope": "all_events", "total_revenue_ls": 4654700, "items": [ … ]}
```

## `GET /api/v1/indicators/latest`

Latest indicator runs: `event` (the most recent event's indicator product) and the latest
MWEP indicator extract, as available.

## `GET /api/v1/market/index`  ·  `GET /api/v1/market/freshness`

Optional market-context rail: deduplicated **asking prices** from public posts (never sale
prices), release-gated by k-anonymity and a confidence threshold. `cells[]` only lists
publishable cells; suppressed cells are counted in `suppressed_cells`. `freshness` compares
the snapshot age with `freshness.market_max_age_days` (default 14) and returns
`stale: true|false`. Both return `404` when no snapshot exists.

With this repository's config the market snapshot is the synthetic `seed/market-snapshot.json`.
Point `paths.limi_db` in `config/pulse.toml` at a compatible read-only SQLite database to use a
live market rail; Maseru Pulse never writes to it.

## `GET /api/v1/mwep/outputs`  ·  `GET /api/v1/mwep/latest?period=`

- `outputs`: last 20 MWEP briefs — `id`, `period`, `contract_version`, `generated_at`,
  `k_threshold`, `suppressed_cells`, `payload_sha256`, `status`.
- `latest`: the most recent brief (or the one for `period`, e.g. `2026-12-19` or
  `2026-12-12/2026-12-13`), with the `payload` (aggregates, value bands, tender mix, market
  context, claims check) and latest `approval`. Cells below k are suppressed. `404` if none.

## `GET /api/v1/governance/policy`  ·  `GET /api/v1/governance/retention`

Written governance policy (principles, external surface, k-anonymity floor, PII rules,
customer/staff fields, claims firewall, market basis) and retention windows plus items
eligible for deletion.

## `GET /api/v1/ontology`  ·  `GET /api/v1/lineage`  ·  `GET /api/v1/approvals`

- `ontology`: object types, relations and counts describing the store.
- `lineage`: provenance records for generated outputs — `output_type`, `output_ref`,
  `output_sha256`, `pipeline`, `inputs[]` with row counts/checksums.
- `approvals`: approval records required before external release of an index or brief.

---

## Behaviour notes

- **404s** return `{"detail": "…"}` with a specific reason (for example unknown event, no
  integrity run yet, no MWEP output — run `pulse mwep build`).
- **Binding**: `pulse serve` binds `127.0.0.1` by default (`api.host` in config). If you expose
  it on another interface, place it behind your own authentication and TLS terminator.
- **CORS**: no cross-origin headers are sent by default; browser clients on another origin
  need a proxy or CORS middleware added in your deployment.
- **Money/time**: integer lisente; storage in UTC with a SAST (+02:00) shadow per receipt.
- **Configuration**: `config/pulse.toml` (gates, tenders, retention, claims firewall, API port).
