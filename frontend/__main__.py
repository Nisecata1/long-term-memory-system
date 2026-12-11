"""Run with the frontend environment: python -m frontend."""

import argparse
import os
import socket
import sys
import time
import webbrowser
from collections.abc import Sequence

import httpx

from .client import api_url

FRONTEND_SERVICE_ID = "memory-rag-frontend"


def _browser_host(host: str) -> str:
    """Resolve wildcard bind addresses into a browser-connectable loopback host."""
    if host in ("0.0.0.0", "::", ""):
        return "127.0.0.1"
    return host


def _build_url(host: str, port: int) -> str:
    """Format an HTTP URL supporting both IPv4/hostnames and IPv6 literals."""
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def _is_port_open(host: str, port: int) -> bool:
    """Return True if a TCP service is already listening on the target host and port."""
    try:
        with socket.create_connection((host, port), timeout=0.15):
            return True
    except OSError:
        return False


def _is_frontend_running(frontend_url: str) -> bool:
    """Probe the frontend health endpoint to verify the active service identity."""
    try:
        response = httpx.get(f"{frontend_url}/health", trust_env=False, timeout=1.0)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("service") == FRONTEND_SERVICE_ID


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for launching or focusing the NiceGUI memory frontend."""
    parser = argparse.ArgumentParser(description="长期记忆网页客户端")
    parser.add_argument("--backend-url", default=os.environ.get("MEMORY_API_URL"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18762)
    parser.add_argument(
        "--show", action="store_true", help="启动后自动打开默认浏览器；若网页客户端已在运行则直接打开页面"
    )
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error("端口号必须在 1 到 65535 之间。")
    try:
        backend_url = api_url(args.backend_url).rstrip("/")
    except ValueError as error:
        print(f"[错误] 后端地址配置无效：{error}", file=sys.stderr, flush=True)
        return 1
    if args.backend_url:
        os.environ["MEMORY_API_URL"] = backend_url

    connect_host = _browser_host(args.host)
    frontend_url = _build_url(connect_host, args.port)
    if _is_port_open(connect_host, args.port):
        if _is_frontend_running(frontend_url):
            if args.show:
                print(f"长期记忆网页客户端已在运行：{frontend_url}", flush=True)
                print("正在默认浏览器中打开页面…", flush=True)
                webbrowser.open(f"{frontend_url}/")
                time.sleep(1.5)
                return 0
            print(f"长期记忆网页客户端已在运行：{frontend_url}", file=sys.stderr, flush=True)
            return 1
        print(
            f"[错误] 端口 {args.port} 已被其他程序占用（{frontend_url}），无法启动长期记忆网页客户端。",
            file=sys.stderr,
            flush=True,
        )
        print("请关闭占用该端口的程序，或通过 --port 参数指定其他端口。", file=sys.stderr, flush=True)
        return 1

    print("长期记忆网页客户端启动中", flush=True)
    print(f"网页地址：{frontend_url}", flush=True)
    print(f"后端地址：{backend_url}", flush=True)
    print("保持此控制台窗口运行，关闭窗口或按 Ctrl+C 可停止前端服务。", flush=True)

    from .app import start

    try:
        start(args.host, args.port, show=args.show)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
