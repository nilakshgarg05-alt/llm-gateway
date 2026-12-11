"""Generate a team API key and the hash to put in config/gateway.yaml.

Usage:  python scripts/create_team_key.py search-team
The plain key is shown once: give it to the team. Only the hash goes in config.
"""
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway.auth import hash_key  # noqa: E402


def main() -> None:
    team = sys.argv[1] if len(sys.argv) > 1 else "team"
    key = f"gw_{team}_{secrets.token_urlsafe(24)}"
    print(f"team:          {team}")
    print(f"api key:       {key}")
    print(f"api_key_hash:  \"{hash_key(key)}\"")


if __name__ == "__main__":
    main()
