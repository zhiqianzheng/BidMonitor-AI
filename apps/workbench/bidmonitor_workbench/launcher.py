"""Launch the persistent local workbench and open its browser interface."""
import argparse
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import urllib.request
import webbrowser
from .paths import runtime_home


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    database = parser.add_mutually_exclusive_group()
    database.add_argument("--shared-library", type=Path, metavar="BIDS_DB",
                          help="Read a running collector's announcement database without starting a collector")
    database.add_argument("--external-collector", type=Path, metavar="BIDS_DB",
                          help="Use a running collector's database and allow team project and lead updates")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=2) as response:
            existing = json.load(response)
        if existing.get("app") == "bidmonitor-workbench":
            if args.shared_library or args.external_collector or existing.get("library_read_only") or existing.get("external_collector"):
                parser.error(f"端口 {args.port} 已有工作台运行，请使用空闲端口连接指定公告库")
            if not args.no_browser:
                webbrowser.open(url)
            return
    except Exception:
        pass
    log_directory = runtime_home() / "data"
    log_directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(handlers=[RotatingFileHandler(log_directory / 'workbench.log',maxBytes=10*1024*1024,backupCount=5,encoding='utf-8'),logging.StreamHandler()],level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s %(message)s')
    if not args.no_browser:
        def open_when_ready():
            for _ in range(60):
                try:
                    with urllib.request.urlopen(url + "/api/health", timeout=1) as response:
                        if json.load(response).get("app") == "bidmonitor-workbench":
                            webbrowser.open(url)
                            return
                except Exception:
                    threading.Event().wait(.5)
        threading.Thread(target=open_when_ready, daemon=True).start()
    import uvicorn
    from .api import create_app
    app = create_app(args.shared_library or args.external_collector, library_read_only=args.shared_library is not None,
                     external_collector=args.external_collector is not None)
    print(f"BidMonitor is running: {url}", flush=True)
    print("Keep this window open. Close it or press Ctrl+C to stop.", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, loop="asyncio", http="h11", ws="none",
                log_config=None, access_log=False)


if __name__ == "__main__":
    main()
