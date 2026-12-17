"""airlock command line: serve the web app, check status, add and verify models."""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__, catalog, config as config_mod, db, drives
from .util import human_size


def cmd_serve(cfg, args) -> int:
    import uvicorn
    from .web.app import create_app

    uvicorn.run(create_app(cfg, background=not args.no_background), host=args.host or cfg.host, port=args.port or cfg.port,
                log_level="info")
    return 0


def cmd_status(cfg, args) -> int:
    for d in drives.status(cfg):
        if d["online"]:
            print(f"{d['name']:<12} online   {human_size(d['free'])} free of {human_size(d['total'])}"
                  f"{'  (catalog)' if d['primary'] else ''}")
        else:
            print(f"{d['name']:<12} offline")
    try:
        with db.session(cfg) as c:
            for r in c.execute("SELECT status, COUNT(*) n, SUM(size_bytes) b FROM variants GROUP BY status"):
                print(f"  {r['status']:<12} {r['n']:>5}  {human_size(r['b'])}")
    except db.CatalogOffline:
        print("Catalog offline: the primary drive isn't connected.")
        return 1
    return 0


def cmd_add(cfg, args) -> int:
    with db.session(cfg) as c:
        for repo in args.repos:
            mid, created = catalog.add_hf_model(cfg, c, repo)
            m = catalog.load_models(c, "id=?", (mid,))[0]
            print(f"{'Added' if created else 'Already listed'}: {m['repo_id']} @ {m['revision'][:12]}")
            for v in m["variants"]:
                print(f"   {v['label']:<24} {v['kind']:<9} {human_size(v['size_bytes']):>10}  {v['status']}")
    return 0


def cmd_init(cfg, args) -> int:
    for d in cfg.drives:
        if drives.is_online(d, fresh=True):
            drives.ensure_root(d)
            print(f"{d.name}: ready at {d.root}")
        else:
            print(f"{d.name}: offline")
    with db.session(cfg):
        pass
    written = db.mirror(cfg)
    print(f"Catalog at {db.catalog_path(cfg)}; copied to: {', '.join(written) or 'none'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="airlock", description="Airlock: Closed Network LLM Archive")
    p.add_argument("--version", action="version", version=f"airlock {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the web app")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--no-background", action="store_true",
                   help="don't run downloads, feeds or torrent builds (for a test copy)")
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("status", help="drives and catalog totals").set_defaults(fn=cmd_status)
    sub.add_parser("init", help="prepare drives and create the catalog").set_defaults(fn=cmd_init)

    a = sub.add_parser("add", help="add Hugging Face repos to the want list")
    a.add_argument("repos", nargs="+")
    a.set_defaults(fn=cmd_add)

    args = p.parse_args(argv)
    cfg = config_mod.load()
    try:
        return args.fn(cfg, args)
    except db.CatalogOffline as e:
        print(f"Archive offline: {e} isn't connected.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
