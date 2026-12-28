"""Offline public-payload benchmark; run after `uv sync --frozen --group dev`.

Run: uv run python .pr/structured_schema_card_benchmark.py --verify-only
No model calls or external data. Live model measurements are recorded separately.
"""

import argparse
import csv
import io
import json
import tempfile
import time
from pathlib import Path

from openhands.sdk.utils import maybe_truncate


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true")
    parser.parse_args()
    records = [
        {
            "id": i,
            "repo": f"org/repo{i % 5}",
            "score": i,
            "note": "synthetic public payload " * 40,
        }
        for i in range(120)
    ]
    records[-1]["meta"] = {"priority": "p0", "tags": ["last"]}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", "repo", "score", "note"])
    for record in records:
        writer.writerow([record[key] for key in ["id", "repo", "score", "note"]])
    payloads = {
        "JSON array": json.dumps(records),
        "JSONL": "\n".join(json.dumps(record) for record in records),
        "nested JSON": json.dumps({"buckets": {"items": records}}),
        "CSV": buffer.getvalue(),
        "optional JSON": json.dumps({"items": records}),
    }
    with tempfile.TemporaryDirectory(prefix="schema-card-") as directory:
        for name, raw in payloads.items():
            outputs = {}
            started = time.perf_counter()
            for arm, limit, enabled in [
                ("default_50k", 50_000, False),
                ("tight_8k", 8_000, False),
                ("schema_card", 8_000, True),
            ]:
                outputs[arm] = maybe_truncate(
                    raw,
                    truncate_after=limit,
                    save_dir=directory,
                    structured_schema_card=enabled,
                )
            card = outputs["schema_card"]
            assert "STRUCTURED SCHEMA CARD" in card
            assert len(card) <= 1600
            path = Path(json.loads(card.split("saved_to: ", 1)[1].splitlines()[0]))
            saved = path.read_text(encoding="utf-8")
            assert saved == raw.replace("\r\n", "\n")
            if name == "CSV":
                rows = list(csv.DictReader(io.StringIO(saved)))
            elif name == "JSONL":
                rows = [json.loads(line) for line in saved.splitlines()]
            else:
                value = json.loads(saved)
                rows = (
                    value["buckets"]["items"]
                    if name == "nested JSON"
                    else value["items"]
                    if name == "optional JSON"
                    else value
                )
            assert len(rows) == 120
            assert sum(int(row["score"]) for row in rows) == 7140
            if name != "CSV":
                assert '"meta"?' in card
            print(
                json.dumps(
                    {
                        "format": name,
                        "payload_bytes": len(raw.encode("utf-8")),
                        "output_chars": {
                            key: len(value) for key, value in outputs.items()
                        },
                        "verify_ms": round((time.perf_counter() - started) * 1000, 2),
                    }
                )
            )


if __name__ == "__main__":
    main()
