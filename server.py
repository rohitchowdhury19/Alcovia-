"""Entrypoint for running the Alcovia assistant tool service."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from app.http_server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Alcovia assistant tool server.")
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "127.0.0.1"),
        help="Host interface to bind (default: 127.0.0.1 or $HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8000")),
        help="Port to listen on (default: 8000 or $PORT).",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    server = create_server(
        data_dir=root / "data",
        log_path=root / "actions_log.jsonl",
        host=args.host,
        port=args.port,
    )
    print(f"Alcovia tool server listening on http://{args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
