"""
Record your own human-paced session against a running gateway.

    make dev                       # gateway on :8000
    poetry run python -m eval.record_human --username you --name s1

Each Enter sends one request and records when it was sent. Read each
response before moving on, as you would when paging through real data;
the point is your natural pacing, not speed. Commands:

    Enter        next page of /gateway/proxy
    p <path>     request a specific path, e.g. "p /health"
    q            stop and save

Recordings go to eval/data/human/<name>.jsonl, one line per request. Aim for
at least five sessions of 30+ requests on different days. The baseline run
refits its human timing model from these files automatically.
"""

import argparse
import getpass
import json
import time
from pathlib import Path

import httpx

from eval.humans import RECORDINGS_DIR


def login(client: httpx.Client, username: str, password: str) -> str:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    resp.raise_for_status()
    return str(resp.json()["access_token"])


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--username", required=True)
    p.add_argument("--name", required=True, help="session name, e.g. s1")
    args = p.parse_args()

    out: Path = RECORDINGS_DIR / f"{args.name}.jsonl"
    if out.exists():
        raise SystemExit(f"{out} exists; pick another --name")
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)

    with httpx.Client(base_url=args.url, timeout=10) as client:
        token = login(client, args.username, getpass.getpass("password: "))
        headers = {"Authorization": f"Bearer {token}"}
        page = 0
        rows = 0
        with out.open("w") as fh:
            while True:
                cmd = input(
                    f"[{rows} recorded] Enter=next, p <path>, q=quit > "
                ).strip()
                if cmd == "q":
                    break
                if cmd.startswith("p "):
                    path = cmd[2:].strip() or "/gateway/proxy"
                else:
                    page += 1
                    path = f"/gateway/proxy?page={page}"
                sent = time.time()
                resp = client.get(path, headers=headers)
                fh.write(
                    json.dumps({"t": sent, "path": path, "status": resp.status_code})
                    + "\n"
                )
                fh.flush()
                rows += 1
                print(f"  {resp.status_code} {resp.text[:200]}")
    print(f"saved {rows} requests to {out}")


if __name__ == "__main__":
    main()
