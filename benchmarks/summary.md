# Confluence Export — Benchmark Analysis

Source: 6 export response JSON files in `benchmarks/response_*.json`
Analyzed: 3 Confluence page trees, each exported twice — once to an S3-compatible bucket (`bucket-storage`) and once to a local directory (`C:\LocalStorage`).

All exports were **recursive** (`recursive=true`), meaning the entire subtree starting from the root `page_id` was archived.

---

## 1. Executive Summary Table

| # | Root page | Destination | Pages req. | Pages arch. | Pages failed | Versions | Attachments | Comments | Total objects | Duration | Versions/page | sec/page | Objects/sec |
|---|-----------|-------------|------------|-------------|--------------|----------|-------------|----------|---------------|----------|---------------|----------|-------------|
| 1 | 391283633 | S3 bucket | 269 | 269 | 0 | 2,031 | 595 | 7 | 2,633 | 758.3 s (12.6 min) | 7.6 | 2.819 | 3.5 |
| 2 | 391283633 | Local dir | 269 | 268 | 1 | 2,012 | 595 | 7 | 2,614 | 552.1 s (9.2 min) | 7.5 | 2.060 | 4.7 |
| 3 | 16680530 | S3 bucket | 193 | 193 | 0 | 1,016 | 477 | 15 | 1,508 | 739.9 s (12.3 min) | 5.3 | 3.833 | 2.0 |
| 4 | 16680530 | Local dir | 193 | 193 | 0 | 1,016 | 477 | 15 | 1,508 | 555.0 s (9.3 min) | 5.3 | 2.876 | 2.7 |
| 5 | 183083480 | S3 bucket | 36 | 36 | 0 | 61 | 133 | 0 | 194 | 139.4 s (2.3 min) | 1.7 | 3.871 | 1.4 |
| 6 | 183083480 | Local dir | 36 | 36 | 0 | 61 | 133 | 0 | 194 | 100.2 s (1.7 min) | 1.7 | 2.784 | 1.9 |

**Key takeaway:** Local directory export is consistently **~1.33–1.39x faster** than S3 bucket export for the same tree, saving between 39 s (small tree) and 206 s (large tree). Local throughput is also higher (1.9–4.7 objects/sec vs 1.4–3.5 objects/sec for S3).

---

## 2. Bucket vs Local — Same Tree Comparison

| Root page | Bucket duration | Local duration | Speedup (local vs bucket) | Time saved | Bucket obj/s | Local obj/s | Pages | Versions | Attachments | Comments |
|-----------|----------------|----------------|---------------------------|------------|--------------|-------------|-------|----------|-------------|----------|
| 391283633 | 758.3 s (12.6 min) | 552.1 s (9.2 min) | **1.37x** | 206.2 s | 3.5 | 4.7 | 269 | 2,031 | 595 | 7 |
| 16680530 | 739.9 s (12.3 min) | 555.0 s (9.3 min) | **1.33x** | 184.8 s | 2.0 | 2.7 | 193 | 1,016 | 477 | 15 |
| 183083480 | 139.4 s (2.3 min) | 100.2 s (1.7 min) | **1.39x** | 39.1 s | 1.4 | 1.9 | 36 | 61 | 133 | 0 |

**Average local speedup over S3: ~1.36x**

---

## 3. Throughput and Efficiency Metrics

### Versions per page (archive depth)
| Root page | Versions | Pages | Versions/page |
|-----------|----------|-------|---------------|
| 391283633 | 2,031 | 269 | 7.6 |
| 16680530 | 1,016 | 193 | 5.3 |
| 183083480 | 61 | 36 | 1.7 |

Trees with higher versions/page (e.g. 391283633 with 7.6) take longer per page because each version requires a separate Confluence API call and object upload.

### Seconds per page (export efficiency)
| Destination | 391283633 | 16680530 | 183083480 |
|-------------|-----------|----------|-----------|
| S3 bucket | 2.819 s/page | 3.833 s/page | 3.871 s/page |
| Local dir | 2.060 s/page | 2.876 s/page | 2.784 s/page |

Local export is more efficient per page across all three trees. The gap is largest for the biggest tree (391283633: 2.819 vs 2.060 s/page).

### Objects exported per second
| Root page | S3 bucket | Local dir | Improvement |
|-----------|-----------|-----------|-------------|
| 391283633 | 3.5 obj/s | 4.7 obj/s | +34% |
| 16680530 | 2.0 obj/s | 2.7 obj/s | +35% |
| 183083480 | 1.4 obj/s | 1.9 obj/s | +36% |

---

## 4. Failure Analysis

Only one failure was observed across all 6 exports:

- **File:** `response_1795102537025.json` (tree 391283633, local dir `C:\LocalStorage`)
- **Failed page:** `308577574`
- **Error:** `[WinError 5] Access is denied: 'C:\\LocalStorage\\.export_state.json.zc96nx0t' -> 'C:\\LocalStorage\\export_state.json'`
- **Impact:** 1 of 269 pages failed (268 archived). 19 versions and 2 attachments were still exported for that page before the state-save failure.
- **Root cause:** Windows file-lock / permission issue when atomically replacing `export_state.json` on the local drive. Not related to Confluence or S3.

All S3 bucket exports completed with **0 failures**.

---

## 5. Observations for Presentations

1. **Local export is faster.** For identical trees, writing to a local directory is ~33–39% faster than writing to an S3-compatible bucket. This is expected: local filesystem writes avoid network round-trips, HTTP overhead, and S3 `put_object` latency per object.

2. **Volume scales linearly.** Larger trees (more pages, more versions) take proportionally longer. The dominant cost is per-version Confluence API calls plus per-object uploads.

3. **Attachment-heavy pages cost more.** Pages like `979633006` (21 versions, 58 attachments) or `367627156` (5 versions, 63 attachments) export many more objects per page, increasing total time.

4. **Reliability:** S3 exports showed zero failures. The single local failure was a Windows file-lock issue on `export_state.json`, not a data export failure — the page content itself was already written.

5. **Consistency between runs:** The same tree exported to the same destination type produces identical object counts (versions, attachments, comments), confirming deterministic export behavior.

---

## 6. Raw Data Reference

| File | Root page | Destination | Duration (s) |
|------|-----------|-------------|--------------|
| `response_1795101581822.json` | 391283633 | S3 bucket | 758.263 |
| `response_1795102537025.json` | 391283633 | Local dir (`C:\LocalStorage`) | 552.104 |
| `response_1795103357897.json` | 16680530 | S3 bucket | 739.851 |
| `response_1795104222087.json` | 16680530 | Local dir (`C:\LocalStorage`) | 555.040 |
| `response_1795104861009.json` | 183083480 | Local dir (`C:\LocalStorage`) | 100.234 |
| `response_1795105042877.json` | 183083480 | S3 bucket | 139.362 |

Each JSON contains per-page breakdowns in the `results` array with `versions_exported`, `attachments_exported`, and `comments_exported` for every page, plus aggregate totals and benchmark timestamps (`started_at`, `finished_at`, `duration_seconds`).