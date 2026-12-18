"""Agent profile names that differ only in case.

Usage: profile_case.py names|variant [STORE_DIR]

Saves `qa-case`, then `QA-CASE`, through `AgentProfileStore` (the run's
store, or STORE_DIR) and reports what the store kept. Whether the two names
are one file depends on the filesystem: `names` describes a case-sensitive
store (two profiles) and `variant` a case-insensitive one (the second save
raises `FileExistsError`). Each mode exits 3 (blocked) on the other kind of
filesystem. No model call is made.
"""

import sys
from pathlib import Path

from sdk_verify import blocked, emit

from openhands.sdk.profiles import AgentProfileStore, OpenHandsAgentProfile


mode = sys.argv[1]
store = (
    AgentProfileStore(base_dir=Path(sys.argv[2]))
    if len(sys.argv) > 2
    else AgentProfileStore()
)
store.base_dir.mkdir(parents=True, exist_ok=True)

probe = store.base_dir / "qa-case-probe.tmp"
probe.touch()
case_insensitive = (store.base_dir / "QA-CASE-PROBE.TMP").exists()
probe.unlink()

if mode == "variant" and not case_insensitive:
    blocked(
        "needs the profile store on a case-insensitive filesystem; "
        f"{store.base_dir} is case-sensitive"
    )
if mode == "names" and case_insensitive:
    blocked(f"{store.base_dir} folds case; the `variant` mode applies")

out: dict = {"ok": True, "case_insensitive": case_insensitive}
store.save(
    OpenHandsAgentProfile(name="qa-case", llm_profile_ref="fast", persona="lower")
)
lower = store.load("qa-case")
try:
    store.save(OpenHandsAgentProfile(name="QA-CASE", llm_profile_ref="smart"))
    out["second_save"] = "saved"
except Exception as exc:  # report the error, the recipe judges it
    out["second_save"] = type(exc).__name__
    out["second_save_message"] = str(exc)

after = store.load("qa-case")
out["lower"] = {
    "same_id": after.id == lower.id,
    "revision": after.revision,
    "llm_profile_ref": after.llm_profile_ref,
    "persona": after.persona,
    "name": after.name,
}
if out["second_save"] == "saved":
    upper = store.load("QA-CASE")
    out["upper"] = {
        "name": upper.name,
        "llm_profile_ref": upper.llm_profile_ref,
        "distinct_id": upper.id != lower.id,
    }
out["files"] = sorted(p.name for p in store.base_dir.glob("*.json"))
out["list"] = sorted(store.list())
for name in ("QA-CASE", "qa-case"):
    store.delete(name)
out["files_after_delete"] = sorted(p.name for p in store.base_dir.glob("*.json"))
emit(out)
