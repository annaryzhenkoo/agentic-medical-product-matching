"""Launch the procurement workspace in locked Offline Demo mode."""
from src.launcher import launch


if __name__ == "__main__":
    raise SystemExit(launch(offline=True))
