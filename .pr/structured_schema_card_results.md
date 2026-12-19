# Structured schema card evidence

The recorded model runs below evaluated the earlier sampled-schema prototype,
not this final implementation. This PR replaces sampling with a complete union
and validates every JSONL/CSV/TSV record. No live model rerun of this final diff
has been performed. The offline benchmark exercises the installed SDK directly.

## Recorded public synthetic workloads

Five formats (JSON object with array, JSONL, nested JSON, CSV, heterogeneous JSON)
were evaluated with three arms per model: head-and-tail at 50,000 characters,
head-and-tail at 8,000 characters, and an opt-in card capped at 1,600 characters.
All payloads were synthetic public data. The two model runs used different payload
sizes, so compare arms within each model rather than models against each other.
There was one run per format and arm, with no confidence interval.

`effective_input_r010 = uncached_input_tokens + 0.1 * cached_input_tokens`
is a normalized input-token cost proxy, not a measured currency charge; it
excludes output-token cost. Reported per-run rounded values are preserved.

| Model / arm | Effective input | Tool calls | Seconds | Fully passing tasks |
| --- | ---: | ---: | ---: | ---: |
| DeepSeek-V4.1-Flash / 50k | 179,256 | 30 | 120.50 | 5/5 |
| DeepSeek-V4.1-Flash / 8k | 147,172 | 34 | 129.89 | 5/5 |
| DeepSeek-V4.1-Flash / card | 93,422 | 17 | 79.88 | 5/5 |
| GPT-6.1-Sol / 50k | 195,569 | 22 | 145.86 | 3/5 |
| GPT-6.1-Sol / 8k | 159,904 | 14 | 96.44 | 3/5 |
| GPT-6.1-Sol / card | 136,603 | 10 | 83.33 | 3/5 |

Card effective input decreased by 47.9%/36.5% against the DeepSeek 50k/8k
arms and 30.2%/14.6% against the GPT 50k/8k arms. It was lower in all ten
format/model cells against both alternatives. Pass/fail outcomes were identical
across arms within each model. The GPT F1/F2 `passed: false` results are retained;
historical experiment notes attribute them to tied maxima in the old generator.
The raw GPT metrics alone do not establish that cause or a per-field score.

[All 30 recorded runs](structured_schema_card_results.jsonl) retain the original
metrics and pass/fail values. These are normalized metrics, not model transcripts.
The offline script generates a fresh public fixture set; it does not recreate
the earlier live-run fixtures or their model transcripts.

## Current implementation verification

```bash
uv sync --frozen --group dev
uv run pytest tests/sdk/utils/test_truncate.py
uv run pre-commit run --files \
  openhands-sdk/openhands/sdk/utils/truncate.py \
  tests/sdk/utils/test_truncate.py
uv run python .pr/structured_schema_card_benchmark.py --verify-only
```

The five offline payloads are all over 120 KB. The script compares all three
output budgets, reads the persisted files, and verifies exact record counts and
aggregations. It makes no model calls. TSV, malformed late records, late optional
fields, nested types, UTF-8 byte caps and tiny budgets are covered by pytest.
