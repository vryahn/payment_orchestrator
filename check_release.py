"""Deployment gate using only production dependencies and synthetic fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parent
    provenance = json.loads((root / "backtest_summary.json").read_text())["provenance"]
    for file, key in (
        ("routing_tables.json", "routing_tables_sha256"),
        ("routing_meta.json", "routing_meta_sha256"),
        ("orchestrator.py", "engine_sha256"),
        ("backtest.py", "replay_sha256"),
        ("synth_attempts.py", "generator_sha256"),
        ("build_routing_tables.py", "builder_sha256"),
    ):
        if hashlib.sha256((root / file).read_bytes()).hexdigest() != provenance[key]:
            raise SystemExit(f"Backtest provenance differs for {file}. Rebuild the replay.")
    env = dict(os.environ, ORCH_ENABLE_SYNTHETIC_LLM="0")
    for key in ("GEMINI_KEY", "MISTRAL_KEY", "VITE_GEMINI_KEY", "VITE_MISTRAL_KEY"):
        env.pop(key, None)
    for suite in ("test_startup.py", "tests.py", "tests_ai.py", "tests_ledger.py", "test_reconcile.py",
                  "test_mcp_tools.py", "evals/test_decline_eval.py", "evals/decline_eval.py"):
        subprocess.run([sys.executable, suite], cwd=root, env=env, check=True)


if __name__ == "__main__":
    main()
