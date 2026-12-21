import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MODE_ENV = "SANOVIO_MODE"


def launch(*, offline: bool, regenerate=False) -> int:
    if not offline:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        if not os.environ.get("NEBIUS_API_KEY", "").strip():
            print("Online mode requires NEBIUS_API_KEY. Set it in your environment or add "
                  "NEBIUS_API_KEY=your_key to the project .env file, then run "
                  "uv run python run_online.py again.", file=sys.stderr)
            return 1
        try:
            from .pipeline.prepare_catalog import prepare
            prepare(regenerate=regenerate)
        except Exception as exc:
            print(f"Catalog preparation failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            print("Check input files, API access, available quota and write permissions. "
                  "Stop concurrent preparation and rerun the online launcher.", file=sys.stderr)
            return 1

    env = os.environ.copy()
    env[MODE_ENV] = "offline" if offline else "online"
    if offline:
        env.pop("NEBIUS_API_KEY", None)
        env.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false",
                   STREAMLIT_BROWSER_GATHER_USAGE_STATS="false")
    try:
        return subprocess.run([sys.executable, "-m", "streamlit", "run", "app.py"],
                              cwd=ROOT, env=env).returncode
    except KeyboardInterrupt:
        return 130
