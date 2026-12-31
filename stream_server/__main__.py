"""Entry point: python3 -m stream_server --config config.ini"""

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from . import log as logmod
from . import migrate
from .config import Config
from .http_server import Context, Server
from .library import Library
from .pipeline import Pipeline
from .posters import Resolver
from .qbt import build as build_client
from .store import Flusher, JsonStore

log = logging.getLogger("main")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="stream-server")
    default_config = Path(__file__).resolve().parent.parent / "config.ini"
    parser.add_argument("--config", default=str(default_config),
                        help="path to config.ini")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--scan-only", action="store_true",
                        help="index the library, print a summary and exit")
    parser.add_argument("--no-pipeline", action="store_true",
                        help="serve the library but do no processing at all")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logmod.setup(args.log_level)

    # Settings migrations run here rather than from the systemd unit.  The
    # installed unit is a copy install.sh made in /etc/systemd/system, so a
    # `git pull` cannot change it either - only the code under version control
    # is actually updated by pulling and restarting, so that is where this has
    # to live for it to ever run.
    for note in migrate.migrate(args.config):
        log.warning("settings: %s", note)

    cfg = Config(args.config)
    if cfg.loaded_from:
        log.info("config: %s", cfg.loaded_from)
    else:
        log.warning("no config file at %s; using defaults", args.config)
    cfg.ensure_dirs()

    log.info("library root: %s", cfg.library_root)
    log.info("download root: %s", cfg.download_root)
    if cfg.dry_run:
        log.warning("DRY RUN is on: nothing will ever be deleted")
    else:
        log.warning("DRY RUN is OFF: verified originals will be deleted")

    resolver = Resolver(cfg) if cfg.posters else None
    lib = Library(cfg, resolver=resolver)
    progress = JsonStore(cfg.state_dir / "progress.json", default={}, min_interval=10.0)
    client = build_client(cfg)
    pipeline = Pipeline(cfg, lib, client, resolver=resolver)

    if args.scan_only:
        count = lib.scan(resolve_online=bool(resolver))
        tree = lib.tree()
        lib.flush()
        print(f"indexed {count} file(s): "
              f"{tree['counts']['series']} series, "
              f"{tree['counts']['movies']} movies, "
              f"{tree['counts']['unsorted']} unsorted")
        for item in tree["unsorted"]:
            print(f"  unsorted: {item['filename']}  ({', '.join(item['reasons']) or 'no reason recorded'})")
        return 0

    stores = [lib.index, lib.overrides, lib.probe_cache, progress, pipeline.state]
    if resolver is not None:
        stores.append(resolver.cache)
    flusher = Flusher(stores, interval=5.0)
    flusher.start()

    ctx = Context(cfg, lib, pipeline, resolver, progress)
    server = Server((cfg.host, cfg.port), ctx)

    if not args.no_pipeline:
        pipeline.start()
    else:
        log.warning("pipeline disabled; library will not be refreshed automatically")
        lib.scan(resolve_online=bool(resolver))

    stopping = threading.Event()

    def shutdown(signum, _frame):
        if stopping.is_set():
            return
        stopping.set()
        log.info("signal %s received, shutting down", signum)
        pipeline.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log.info("listening on http://%s:%d", cfg.host, cfg.port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        flusher.stop()
        lib.flush()
        progress.flush(force=True)
        pipeline.state.flush(force=True)
        if resolver is not None:
            resolver.flush()
        log.info("state saved; goodbye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
