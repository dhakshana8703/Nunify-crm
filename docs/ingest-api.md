# External Scraper Ingest API (R4-07)

Connect an external scraper script to Nunify Outbound CRM over authenticated HTTPS JSON without uploading CSV or Excel files manually. The CRM does **not** run external scraper code; your script runs on its own schedule and submits records into the shared staging and promotion pipeline.

## 1. Create and manage a source API key

1. Sign in as an **Admin** and open **Sources**.
2. Under **External ingest**, enter a **Source name** and **Source ID** (lowercase letters, digits, and hyphens, 2-40 characters, e.g. `partner-events`), then click **Generate key**.
3. Copy the generated key immediately and store it in your scraper's secret manager. Nunify stores only its SHA-256 hash and never displays the raw key again.
4. Send it on every API request using:
   ```http
   Authorization: Bearer <YOUR_SOURCE_KEY>
   ```
5. To rotate a key, submit the same Source ID again. To disable it immediately, click **Revoke key** on the source card. A revoked or invalid key returns `401 Unauthorized`, and one source's key cannot access another source.

## 2. Promotion mode, defaults, and filters

- **Default:** `preview` (Admin review required on **Sources** before records enter CRM Accounts).
- **Automatic:** Admins can switch **Completed runs** on the source card to **Promote eligible rows automatically**. External callers cannot override this setting.
- **Defaults and filters:** If an Admin saved a reusable source template (`defaults_json`: `organization_type`, `platform`, `region`, `tags`) for the source, blank row fields inherit those defaults during promotion (explicit row values are never overwritten). If a promotion policy is saved for the source (`types`, `min_members`, `include`, `exclude`), rows outside the policy remain held in staging (`staged`) with the filter reason.
- All promoted rows go through the same normalization, suppression, root-domain matching, and audit controls as R4-01 and R4-02.

## 3. Limits and rate limiting

| Limit | Value | On violation |
|---|---|---|
| Records per batch | `1` to `1,000` | `400 Bad Request` |
| Request body size | `2 MiB` | `413 Payload Too Large` |
| Fields per record | Up to `64` flat JSON values (`string`, `number`, `boolean`, or `null`) | Per-record error in `errors` |
| Rate limit per key | `60` requests per minute (rolling 60s window) | `429 Too Many Requests` with `Retry-After: 60` |

Every API request is logged in `scraper_api_requests` with the source ID, operation, SHA-256 credential hash (or `null` for invalid keys), timestamp, and HTTP status code. Raw keys and `Authorization` headers are never logged.

## 4. Field names (R4-01 mapping contract)

Required per record:
- `name` (organization name, non-empty, max 200 characters)
- `website` **or** `domain` (valid public website URL or domain; malformed/local values fail per-record validation)

Optional account and contact fields (matching R4-01 mapping):
- `source_id` (stable organization/listing ID, max 200 characters; strongly recommended)
- `source_url` (original listing/page URL)
- `organization_type`, `country`, `region`, `city`, `members`, `account_phone`, `linkedin_company_url`, `platform`, `tags`
- Extra flat attributes (for example `category`, `type`, `last_updated`) are accepted and preserved in staging.

## 5. Endpoint reference

### 5.1 Open a run — `POST /api/ingest/{source_id}/runs`

Request:
```json
{
  "idempotency_key": "2026-12-21-snapshot",
  "input_name": "Partner directory export"
}
```

Response (`201 Created`, or `200 OK` on idempotent replay):
```json
{
  "run_id": 12,
  "source_run_id": null,
  "state": "open",
  "promotion": "preview",
  "received_batches": 0,
  "highest_batch_number": 0,
  "staged_records": 0
}
```

### 5.2 Submit a batch — `POST /api/ingest/{source_id}/runs/{run_id}/records`

Request:
```json
{
  "idempotency_key": "2026-12-21-batch-1",
  "batch_number": 1,
  "records": [
    {
      "source_id": "organization-389",
      "name": "Example Industry Association",
      "website": "https://example.org",
      "source_url": "https://example.org/about",
      "organization_type": "Association",
      "country": "United States",
      "members": "5,000-9,999",
      "category": "Engineering"
    },
    {
      "name": "Broken Row",
      "domain": "local"
    }
  ]
}
```

Response (`201 Created`, or `200 OK` on idempotent replay):
```json
{
  "run_id": 12,
  "batch_number": 1,
  "accepted": 1,
  "superseded": 0,
  "errors": [
    {
      "record": 2,
      "error": "Provide an organization name and a valid public website or domain."
    }
  ]
}
```

- `errors` uses 1-based record indices matching the submitted `records` array.
- Valid rows in the same batch are still staged even if another row fails validation.
- To correct a row before closing the run, submit it in a new numbered batch with a new `idempotency_key`. Higher `batch_number` values supersede older versions.

### 5.3 Complete a run — `POST /api/ingest/{source_id}/runs/{run_id}/complete`

Request (empty body `{}` is accepted; passing `expected_batches` verifies no batch was dropped):
```json
{
  "expected_batches": 1
}
```

Response (`202 Accepted`, or `200 OK` on idempotent replay):
```json
{
  "run_id": 12,
  "source_run_id": 45,
  "state": "ready",
  "promotion": "preview",
  "received_batches": 1,
  "highest_batch_number": 1,
  "staged_records": 1
}
```

- In `preview` mode, `state` is `"ready"` until an Admin approves promotion on **Sources**.
- In `automatic` mode, `state` is `"queued"` for the CRM worker. If another run for the same source is still active, completion returns `409 Conflict` so you can retry safely.
- Completion copies the run into the shared CRM `source_runs` / `source_run_rows` staging workflow (human CSV/Excel/JSON uploads use `raw_records`, which requires a `file_upload_runs.uploader_id` user reference; external API runs use `source_run_rows` because machine keys have no human uploader).
- The source card in **Sources** displays the reconciled latest-run summary (`staged`, `promoted`, `created`, `merged`, `unchanged`, `suppressed`, `not promoted`). Because `source_run_rows` tracks policy-filtered rows as `result = "staged"` with the filter reason in `detail`, those rows are counted under **`awaiting` / `not promoted`** rather than a separate `filtered` counter.

### 5.4 Check run status — `GET /api/ingest/{source_id}/runs/{run_id}`

Returns the same summary JSON (`run_id`, `source_run_id`, `state`, `promotion`, `received_batches`, `highest_batch_number`, `staged_records`).

## 6. Idempotency and retry rules

- **Run retry:** reuse the exact same `idempotency_key` and `input_name` on `POST /runs`. Reusing the key with a different `input_name` returns `409`.
- **Batch retry:** reuse the exact same `idempotency_key`, `batch_number`, and `records` on `POST /records`. Different data with the same key returns `409`.
- **Record deduplication within a run:**
  - **`source_id` takes priority:** when `source_id` is supplied, it matches and updates that staged record even if the organization `name` changes in a later batch (higher `batch_number` wins).
  - **`(root_domain, normalized_name)` fallback:** when `source_id` is omitted, records match by root domain plus normalized organization name. Re-sending the same organization on a subdomain (e.g. `events.example.org` vs `example.org`) updates the staged record instead of duplicating it, while distinct organization names sharing a root domain (such as parent and chapter) stay separate for safe review.
- **Transient failures & rate limits:** on `5xx` or network timeouts, retry with exponential backoff using the same `idempotency_key`. On `429`, wait at least `Retry-After` seconds (`60`).

## 7. Quick Python example

```python
import os
import requests

BASE_URL = os.environ["NUNIFY_CRM_URL"].rstrip("/")
SOURCE_ID = os.environ["NUNIFY_SOURCE_ID"]
API_KEY = os.environ["NUNIFY_SOURCE_KEY"]

headers = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
}

def post(path, payload):
    response = requests.post(f"{BASE_URL}{path}", headers=headers, json=payload, timeout=30)
    response.raise_for_status()
    return response.json()

run = post(f"/api/ingest/{SOURCE_ID}/runs", {
    "idempotency_key": "2026-12-21-run-1",
    "input_name": "Partner scraper snapshot",
})
run_id = run["run_id"]

receipt = post(f"/api/ingest/{SOURCE_ID}/runs/{run_id}/records", {
    "idempotency_key": "2026-12-21-run-1-batch-1",
    "batch_number": 1,
    "records": [
        {
            "source_id": "partner-org-1",
            "name": "Example Industry Association",
            "website": "https://example.org",
            "organization_type": "Association",
            "country": "United States",
            "members": "1,000-4,999",
        }
    ],
})
print("Accepted:", receipt["accepted"], "Errors:", receipt["errors"])

completed = post(f"/api/ingest/{SOURCE_ID}/runs/{run_id}/complete", {
    "expected_batches": 1,
})
print("Completed:", completed["state"], "source_run_id:", completed["source_run_id"])
```

## 8. Quick Node.js example (Node 18+)

```javascript
const baseUrl = process.env.NUNIFY_CRM_URL.replace(/\/$/, "");
const sourceId = process.env.NUNIFY_SOURCE_ID;
const apiKey = process.env.NUNIFY_SOURCE_KEY;

async function post(path, body) {
  const res = await fetch(`${baseUrl}${path}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${apiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  }
  return res.json();
}

const run = await post(`/api/ingest/${sourceId}/runs`, {
  idempotency_key: "2026-12-21-run-1",
  input_name: "Partner scraper snapshot",
});

const receipt = await post(`/api/ingest/${sourceId}/runs/${run.run_id}/records`, {
  idempotency_key: "2026-12-21-run-1-batch-1",
  batch_number: 1,
  records: [
    {
      source_id: "partner-org-1",
      name: "Example Industry Association",
      website: "https://example.org",
      organization_type: "Association",
      country: "United States",
      members: "1,000-4,999",
    },
  ],
});
console.log("Accepted:", receipt.accepted, "Errors:", receipt.errors);

const completed = await post(`/api/ingest/${sourceId}/runs/${run.run_id}/complete`, {
  expected_batches: 1,
});
console.log("Completed:", completed.state, "source_run_id:", completed.source_run_id);
```

## 9. Legacy endpoint

The older single-batch `POST /api/sources/{source_id}/ingest` endpoint remains available for established senders.
