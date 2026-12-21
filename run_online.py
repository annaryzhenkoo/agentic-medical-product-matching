"""Launch the procurement workspace in locked Online mode."""
import argparse

from src.launcher import launch


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--regenerate", action="store_true", help="Rebuild the catalog using paid Nebius calls")
    raise SystemExit(launch(offline=False, regenerate=parser.parse_args().regenerate))
