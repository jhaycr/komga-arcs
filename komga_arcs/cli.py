#!/usr/bin/env python3
"""komga-arcs — keep Komga reading lists in sync with community CBL story arcs.

Subcommands:
  init    scaffold a config file and print next steps.
  sync    incremental run: pull the CBL repo, find books added since the last
          run, update every tracked reading list whose source now matches more
          (or fewer) books, refresh custom-rule lists, optionally auto-import
          new lists matching your policy, and report other candidates.
          Flags: --dry-run (report only), --full (reconsider every list),
          --since ISO8601 (override the last-run timestamp).
  add     import a single CBL as a reading list (by repo-relative path or
          filename substring) and track it for future syncs.
  status  show state: last run, tracked lists and their sources.

Configuration lives at ~/.config/komga-arcs/config.json (override with
--config or $KOMGA_ARCS_CONFIG); mutable data (the CBL repo clone and
state.json) lives at ~/.local/share/komga-arcs (override with "data_dir").
"""
import argparse
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .matcher import norm, numkey, name_num, YEAR_RE, build_index, match_cbl

DEFAULT_CBL_REPO = "https://github.com/DieselTech/CBL-ReadingLists.git"

DEFAULT_CONFIG = {
    "komga_url": "http://localhost:25600",
    "api_key": "PUT-YOUR-KOMGA-API-KEY-HERE",
    "library_name": "Comics",
    "cbl_repo": DEFAULT_CBL_REPO,
    "ssh_host": None,
    "data_dir": None,
    "auto_import": {
        "enabled": False,
        "name_regex": None,
        "path_contains": "/Events/",
        "min_coverage": 0.65,
        "min_books": 3,
    },
}


def config_path(args):
    return (getattr(args, "config", None)
            or os.environ.get("KOMGA_ARCS_CONFIG")
            or os.path.join(os.path.expanduser("~"), ".config", "komga-arcs",
                            "config.json"))


def load_config(args):
    p = config_path(args)
    if not os.path.exists(p):
        sys.exit(f"no config at {p} — run 'komga-arcs init' first")
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(json.load(open(p)))
    ai = dict(DEFAULT_CONFIG["auto_import"])
    ai.update(cfg.get("auto_import") or {})
    cfg["auto_import"] = ai
    return cfg


def data_dir(cfg):
    d = cfg.get("data_dir") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "komga-arcs")
    os.makedirs(d, exist_ok=True)
    return d


class Api:
    """Komga REST client.

    Direct HTTP by default. If ``ssh_host`` is set, every call is a curl run
    on that host over ssh instead — for setups where Komga only listens on
    the server's localhost. In ssh mode the API key appears briefly in the
    remote host's process list; that host is the one that owns the key.
    """

    def __init__(self, cfg):
        self.cfg = cfg

    def __call__(self, path, method="GET", body=None):
        if self.cfg.get("ssh_host"):
            return self._ssh(path, method, body)
        url = self.cfg["komga_url"] + "/api/v1" + path
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-API-Key": self.cfg["api_key"],
                     "Content-Type": "application/json",
                     "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            out = r.read().decode()
        return json.loads(out) if out.strip() else None

    def _ssh(self, path, method, body):
        url = self.cfg["komga_url"] + "/api/v1" + path
        cmd = ["ssh", "-o", "BatchMode=yes", self.cfg["ssh_host"],
               "curl -s -X " + method +
               " -H " + shlex.quote("X-API-Key: " + self.cfg["api_key"]) +
               " -H 'Content-Type: application/json'" +
               (" -d @-" if body is not None else "") +
               " " + shlex.quote(url)]
        r = subprocess.run(cmd,
                           input=json.dumps(body) if body is not None else None,
                           capture_output=True, text=True, timeout=180)
        out = r.stdout.strip()
        return json.loads(out) if out else None


def inventory(api, cfg):
    """All books in the configured library, with series FOLDER names attached."""
    libs = api("/libraries")
    lid = next((l["id"] for l in libs if l["name"] == cfg["library_name"]), None)
    if lid is None:
        sys.exit(f"no library named {cfg['library_name']!r} "
                 f"(found: {', '.join(l['name'] for l in libs)})")
    books, page = [], 0
    while True:
        d = api(f"/books?library_id={lid}&size=1000&page={page}&deleted=false")
        for b in d["content"]:
            books.append({"id": b["id"], "name": b["name"],
                          "num": b["metadata"].get("number", ""),
                          "created": b.get("created", ""),
                          "seriesId": b["seriesId"]})
        if d["last"]:
            break
        page += 1
    series, page = {}, 0
    while True:
        d = api(f"/series?library_id={lid}&size=500&page={page}&deleted=false")
        for s in d["content"]:
            series[s["id"]] = urllib.parse.unquote(
                (s.get("url") or "").rstrip("/").split("/")[-1]) or s["name"]
        if d["last"]:
            break
        page += 1
    for b in books:
        b["series"] = series.get(b["seriesId"], "?")
    return books


def series_range_ids(books, spec):
    """Custom rule: {"series": [folder names in order], "lo": n, "hi": n}."""
    out = []
    for b in books:
        if b["series"] not in spec["series"]:
            continue
        n = name_num(b["name"]) or b["num"]
        try:
            v = float(n)
        except (TypeError, ValueError):
            continue
        if spec.get("lo") is not None and v < spec["lo"]:
            continue
        if spec.get("hi") is not None and v > spec["hi"]:
            continue
        out.append((spec["series"].index(b["series"]), v, b["id"]))
    return [i for _, _, i in sorted(out)]


def load_state(cfg):
    p = os.path.join(data_dir(cfg), "state.json")
    return json.load(open(p)) if os.path.exists(p) else {"last_run": None,
                                                         "lists": {}}


def save_state(cfg, st):
    json.dump(st, open(os.path.join(data_dir(cfg), "state.json"), "w"),
              indent=1)


def ensure_repo(cfg):
    repo = os.path.join(data_dir(cfg), "cbl")
    if not os.path.isdir(os.path.join(repo, ".git")):
        print(f"cloning {cfg['cbl_repo']} ...")
        subprocess.run(["git", "clone", "--depth", "1", cfg["cbl_repo"], repo],
                       check=True)
    else:
        subprocess.run(["git", "-C", repo, "pull", "--ff-only", "-q"],
                       check=False)
    return repo


def clean_event_name(fname):
    c = re.sub(r"^\[[^\]]*\]\s*", "",
               os.path.splitext(os.path.basename(fname))[0])
    c = re.sub(r"\((Marvel Comics|DC Comics|Official|LoCG|WEB-CBRO|CBRO|CBH|"
               r"MG|UXRO|CBT)\)", "", c)
    return re.sub(r"^\(?\d{4}[-–]?\d*\)?\s*", "", c).strip(" -")


def _evkey(s):
    """Name key for duplicate detection: year- and tag-insensitive."""
    return norm(re.sub(r"\(\d{4}\)|\[\d+\]", "", s)).replace(" saga", "")


def cmd_init(args):
    p = config_path(args)
    if os.path.exists(p):
        sys.exit(f"config already exists at {p}")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(DEFAULT_CONFIG, f, indent=2)
        f.write("\n")
    os.chmod(p, 0o600)
    print(f"wrote {p} (mode 600)\n"
          "Edit it: set komga_url and api_key (Komga → Account settings → "
          "API keys),\nand library_name to your comics library. "
          "Then run: komga-arcs sync --dry-run")


def cmd_sync(args):
    cfg = load_config(args)
    api = Api(cfg)
    st = load_state(cfg)
    repo = ensure_repo(cfg)
    books = inventory(api, cfg)
    idx = build_index(books)
    since = args.since or (None if args.full else st.get("last_run"))
    recent = [b for b in books
              if not since or (b["created"] and b["created"] > since)]
    print(f"{len(books)} books; {len(recent)} added since {since or 'ever'}")

    new_keys = set()
    for b in recent:
        key = norm(YEAR_RE.sub("", b["series"]))
        new_keys.add((key, numkey(name_num(b["name"]) or b["num"])))

    related, cbl_paths = set(), []
    for root, _, files in os.walk(repo):
        for f in files:
            if f.endswith(".cbl"):
                cbl_paths.append(os.path.join(root, f))
    for p in cbl_paths:
        try:
            tree = ET.parse(p)
        except ET.ParseError:
            continue
        for bk in tree.getroot().findall(".//Book"):
            k = (norm(bk.get("Series", "")), numkey(bk.get("Number", "")))
            if k in new_keys or args.full:
                related.add(p)
                break
    print(f"{len(related)} reading-list files reference the new books")

    existing = {r["name"]: r for r in api("/readlists?unpaged=true")["content"]}
    tracked_by_src = {v["source"]: k for k, v in st["lists"].items()
                      if v.get("type") == "cbl"}
    ai = cfg["auto_import"]
    name_re = re.compile(ai["name_regex"], re.I) if ai.get("name_regex") else None
    updated = imported = 0
    candidates = []
    for p in sorted(related):
        rel = os.path.relpath(p, repo)
        try:
            matched, missing, n = match_cbl(idx, p)
        except ET.ParseError:
            continue
        ids = list(dict.fromkeys(matched))
        name = tracked_by_src.get(rel)
        if name and name in existing:
            rl = api(f"/readlists/{existing[name]['id']}")
            if rl.get("bookIds") != ids and ids:
                if not args.dry_run:
                    api(f"/readlists/{existing[name]['id']}", method="PATCH",
                        body={"bookIds": ids})
                st["lists"][name]["count"] = len(ids)
                print(f"UPDATED {name}: "
                      f"{len(rl.get('bookIds', []))} -> {len(ids)} books")
                updated += 1
            continue
        ev = clean_event_name(p)
        if any(_evkey(ev) == _evkey(e) for e in existing):
            continue  # already covered under a different source/name
        cov = len(ids) / n if n else 0
        wanted = (ai.get("enabled")
                  and (not ai.get("path_contains")
                       or ai["path_contains"] in p.replace(os.sep, "/"))
                  and (name_re is None or name_re.search(ev)))
        if wanted and cov >= ai["min_coverage"] and len(ids) >= ai["min_books"]:
            if not args.dry_run:
                api("/readlists", method="POST", body={
                    "name": ev, "ordered": True, "bookIds": ids,
                    "summary": f"Auto-imported {datetime.date.today()} by "
                               f"komga-arcs from {rel}. Matched {len(ids)}/{n}."})
            st["lists"][ev] = {"type": "cbl", "source": rel, "count": len(ids)}
            existing[ev] = {"id": None}
            print(f"IMPORTED {ev}: {len(ids)}/{n}")
            imported += 1
        elif len(ids) >= 3 and cov >= 0.3 and "Master Reading Order" not in rel:
            candidates.append((norm(ev), cov, f"{ev}: {len(ids)}/{n} ({rel})"))

    for name, v in st["lists"].items():
        if v.get("type") != "custom":
            continue
        ids = []
        for spec in v["rules"]:
            ids += series_range_ids(books, spec)
        ids = list(dict.fromkeys(ids))
        if name in existing:
            rl = api(f"/readlists/{existing[name]['id']}")
            if rl.get("bookIds") != ids and ids:
                if not args.dry_run:
                    api(f"/readlists/{existing[name]['id']}", method="PATCH",
                        body={"bookIds": ids})
                print(f"UPDATED {name} (custom): "
                      f"{len(rl.get('bookIds', []))} -> {len(ids)}")
                updated += 1
        v["count"] = len(ids)

    # sequence siblings: untracked CBLs in dirs where tracked sources dominate
    fam_dirs = {}
    for name, v in st["lists"].items():
        if v.get("type") == "cbl":
            fam_dirs.setdefault(os.path.dirname(v["source"]), []).append(name)
    tracked_srcs = {v["source"] for v in st["lists"].values()
                    if v.get("type") == "cbl"}
    sibs = []
    for d, names in fam_dirs.items():
        if len(names) < 2:
            continue
        full = os.path.join(repo, d)
        if not os.path.isdir(full):
            continue
        total = sum(1 for f in os.listdir(full) if f.endswith(".cbl"))
        if total == 0 or len(names) / total < 0.5:
            continue  # a catalog dir, not a sequence family
        for f in sorted(os.listdir(full)):
            src = os.path.join(d, f).replace(os.sep, "/")
            if f.endswith(".cbl") and src not in tracked_srcs:
                sibs.append(f"{d}/{f}")
    if sibs:
        print(f"\nUntracked siblings in tracked source families ({len(sibs)}) "
              f"— complete a sequence with the 'add' command:")
        for s in sibs[:15]:
            print("  ", s)

    if candidates:
        best = {}
        for k, cov, line in candidates:
            if k not in best or cov > best[k][0]:
                best[k] = (cov, line)
        print(f"\nCandidates NOT auto-imported ({len(best)}) — "
              f"review and import with 'add':")
        for _, line in sorted(best.values(), key=lambda x: -x[0])[:40]:
            print("  ", line)
    if not args.dry_run:
        newest = max((b["created"] for b in books if b["created"]),
                     default=None)
        st["last_run"] = newest or datetime.datetime.utcnow().isoformat()
        save_state(cfg, st)
    print(f"\nsync done: {updated} updated, {imported} imported"
          + (" (dry-run, nothing written)" if args.dry_run else ""))


def cmd_add(args):
    cfg = load_config(args)
    api = Api(cfg)
    st = load_state(cfg)
    repo = ensure_repo(cfg)
    cand = []
    if os.path.exists(os.path.join(repo, args.cbl)):
        cand = [os.path.join(repo, args.cbl)]
    else:
        for root, _, files in os.walk(repo):
            for f in files:
                if f.endswith(".cbl") and args.cbl.lower() in f.lower():
                    cand.append(os.path.join(root, f))
    if len(cand) != 1:
        print(f"{len(cand)} matches for '{args.cbl}':")
        for c in cand[:20]:
            print("  ", os.path.relpath(c, repo))
        sys.exit(1)
    path = cand[0]
    rel = os.path.relpath(path, repo)
    books = inventory(api, cfg)
    idx = build_index(books)
    matched, missing, n = match_cbl(idx, path)
    ids = list(dict.fromkeys(matched))
    name = args.name or clean_event_name(path)
    if not ids:
        sys.exit(f"no matches for {rel} — not importing")
    existing = {r["name"] for r in api("/readlists?unpaged=true")["content"]}
    if name in existing:
        sys.exit(f"a list named '{name}' already exists — "
                 f"pass --name to disambiguate")
    api("/readlists", method="POST", body={
        "name": name, "ordered": True, "bookIds": ids,
        "summary": f"Imported {datetime.date.today()} by komga-arcs "
                   f"from {rel}. Matched {len(ids)}/{n}."})
    st["lists"][name] = {"type": "cbl", "source": rel, "count": len(ids)}
    save_state(cfg, st)
    print(f"IMPORTED {name}: {len(ids)}/{n}")
    if missing:
        print(f"missing {len(missing)}:")
        for s, v, num, _ in missing[:15]:
            print(f"  {s} #{num} ({v})")


def cmd_status(args):
    cfg = load_config(args)
    st = load_state(cfg)
    print("last run:", st.get("last_run"))
    print(f"{len(st['lists'])} tracked lists:")
    for name, v in sorted(st["lists"].items()):
        src = v.get("source") if v.get("type") == "cbl" else "custom rules"
        print(f"  {name} [{v.get('count', '?')} books] <- {src}")


def main():
    ap = argparse.ArgumentParser(prog="komga-arcs", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="path to config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="scaffold a config file")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("sync", help="update tracked lists for new books")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--full", action="store_true")
    p.add_argument("--since", help="ISO8601 timestamp override")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("add", help="import one CBL as a reading list")
    p.add_argument("cbl", help="repo-relative path or filename substring")
    p.add_argument("--name", help="list name (default: cleaned event name)")
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("status", help="show tracked lists")
    p.set_defaults(fn=cmd_status)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
