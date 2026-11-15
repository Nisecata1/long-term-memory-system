"""Run with the frontend environment: python -m frontend."""

import argparse
import os


def main():
    parser = argparse.ArgumentParser(description="长期记忆网页客户端")
    parser.add_argument("--backend-url", default=os.environ.get("MEMORY_API_URL"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18762)
    args = parser.parse_args()
    if args.backend_url:
        os.environ["MEMORY_API_URL"] = args.backend_url
    from .app import start
    start(args.host, args.port)


if __name__ == "__main__":
    main()
