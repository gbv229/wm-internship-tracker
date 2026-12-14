"""Run one update: fetch every company, filter to wealth-management
internships, parse the details, merge with what was seen before, and write
the JSON files the website reads.

    python -m scraper.run                # normal run
    python -m scraper.run --only "Morgan Stanley,Fidelity"   # a few firms (debugging)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import browser, early, feeds, parse, sources

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
REFRESH_DAYS = 3          # re-read a posting's full text this often (deadlines get added later)
MAX_DETAILS_PER_RUN = 900 # politeness cap; anything left over is picked up next run
CLOSE_AFTER_MISSES = 2    # a posting must vanish from 2 successful runs before it's marked closed
KEEP_CLOSED_DAYS = 400
PARSER_VERSION = 11      # bump when parse rules change so stored postings are re-read


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def dump(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=True) + "\n")


class Budget:
    def __init__(self, n):
        self.n = n
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.n <= 0:
                return False
            self.n -= 1
            return True


def scrape_company(s, co: dict, prev: dict, seen: dict, today: date, budget: Budget):
    """Returns (postings dict, rejected ids, status dict)."""
    postings: dict[str, dict] = {}
    rejected: dict[str, str] = {}
    status = {"sources": []}
    for src in co["sources"]:
        kind, cfg = next(iter(src.items()))
        st = {"kind": kind, "ok": False}
        try:
            if kind == "page":
                h, links = sources.page_fingerprint(s, cfg["url"])
                st.update(ok=True, hash=h, links=links)
            else:
                jobs = sources.FETCHERS[kind](s, cfg, today)
                st.update(ok=True, listed=len(jobs))
                for j in jobs:
                    rec = handle_job(j, co, prev.get(j.id), seen, today, budget, rejected)
                    if rec:
                        postings[j.id] = rec
                st["matched"] = sum(1 for p in postings.values() if p["source"] == kind)
        except sources.Skipped as e:
            st.update(ok=False, skipped=True, error=str(e))
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            st.update(ok=False, error=msg[:300])
            print(f"  ! {co['name']} [{kind}] {msg[:200]}", file=sys.stderr)
        status["sources"].append(st)
    return postings, rejected, status


def handle_job(j, co, old, seen, today, budget, rejected):
    if j.id in seen and not old:
        return None                       # already judged not relevant
    focus = co.get("focus", "mixed")
    tracks = co.get("tracks") or ["wealth"]

    title_intern = parse.is_internship(j.title)
    # "2027 Wealth Management Program" -style titles need the body to decide
    maybe = not title_intern and bool(re.search(r"\b20\d\d\b", j.title)) and \
        bool(re.search(r"(?i)program|analyst", j.title))
    if not title_intern and not maybe:
        rejected[j.id] = "not internship"
        return None
    if focus == "mixed" and not parse.tracks_for(j.title, "", focus, tracks) and not parse.is_early(j.title) \
            and not j.text and not j._detail and not old:
        rejected[j.id] = "not relevant"
        return None

    # at single-business firms the title alone can rule a role out: no need to read it
    if focus != "mixed" and not parse.tracks_for(j.title, "", focus, tracks) and not parse.is_early(j.title):
        rejected[j.id] = "not relevant"
        return None

    fresh = old and old.get("v") == PARSER_VERSION and old.get("detail_at") and \
        (today - date.fromisoformat(old["detail_at"])).days < REFRESH_DAYS
    if old and fresh:
        rec = dict(old)
        rec.update(last_seen=today.isoformat(), status="open", misses=0, title=j.title, url=j.url)
        rec.pop("closed_on", None)
        return rec

    if not j.text:
        if not budget.take():
            if old:                       # keep the old parse; refresh next run
                rec = dict(old)
                rec.update(last_seen=today.isoformat(), status="open", misses=0)
                rec.pop("closed_on", None)
                return rec
            return None                   # new posting, out of budget: next run
        j.detail()
    text = j.text or ""

    if maybe and not parse.is_internship(j.title, text):
        rejected[j.id] = "not internship"
        return None
    matched = parse.tracks_for(j.title, text, focus, tracks)
    if parse.is_early(j.title):
        matched.append("early")       # shown on the Early programs tab, whatever the division
    if not matched:
        rejected[j.id] = "not relevant"
        return None

    posted = j.posted or (date.fromisoformat(old["posted"]) if old and old.get("posted") else None)
    season, inferred = parse.season(j.title, text, posted or today)
    classes, class_ev = parse.class_years(text, season)
    dl, dl_ev = parse.deadline(text, posted or today)
    if not dl and j.closes:
        dl, dl_ev = j.closes, "Posting close date listed by the employer's careers system."
    loc = j.location
    if not loc and text:
        m = re.search(r"(?i)\blocations?:?\s*([A-Z][^\n]{2,80})", text)
        cand = m.group(1).strip() if m else ""
        # keep it only if it actually reads as a place, not a sentence from the description
        loc = cand if cand and parse.regions(cand) and len(cand.split()) <= 8 else ""

    return {
        "id": j.id,
        "company": co["name"],
        "company_type": co["type"],
        "tracks": matched,
        "title": j.title,
        "url": j.url,
        "location": loc,
        "region": parse.region(loc, j.title),
        "regions": parse.regions(loc, j.title),
        "season": season,
        "season_inferred": inferred,
        "classes": classes,
        "class_evidence": class_ev,
        "deadline": dl.isoformat() if dl else None,
        "deadline_evidence": dl_ev,
        "posted": (posted or (date.fromisoformat(old["first_seen"]) if old else today)).isoformat(),
        "first_seen": old["first_seen"] if old else today.isoformat(),
        "last_seen": today.isoformat(),
        "status": "open",
        "misses": 0,
        "pay": parse.pay(text),
        "gpa": parse.gpa(text),
        "sponsorship": parse.sponsorship(text),
        "work_mode": parse.work_mode(text, j.remote_hint),
        "weeks": parse.weeks(text),
        "function": parse.function(j.title, matched[0] if matched[0] != "early" else "wealth"),
        "level": parse.level(j.title, text),
        "source": j.source,
        "detail_at": today.isoformat() if text else None,
        "v": PARSER_VERSION,
    }


def _req_key(pid: str) -> str:
    """Requisition number from a posting id: wd:truist:R0119116-1 -> r0119116."""
    tail = pid.rsplit(":", 1)[-1]
    return re.sub(r"-\d{1,2}$", "", tail).lower()


def _title_key(p: dict) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (p.get("title") or "").lower()).strip()


def write_workday_boards(companies: list[dict]):
    """The board list the Mac's Workday reader works from (tools/local_workday.py)."""
    DATA.mkdir(parents=True, exist_ok=True)
    boards = []
    for co in companies:
        for src in co["sources"]:
            kind, cfg = next(iter(src.items()))
            if kind == "workday":
                boards.append({"key": sources.wd_key(cfg), "company": co["name"], "host": cfg["host"], "tenant": cfg["tenant"],
                               "site": str(cfg["site"]), "path_prefix": cfg.get("path_prefix", ""),
                               "priority": bool(co.get("priority"))})
    (DATA / "workday_boards.json").write_text(json.dumps({"boards": boards}, indent=1) + "\n")


def migrate_switched_sources(out: dict, results: dict, companies: list[dict], today: date) -> int:
    """When a firm moves to a different source (e.g. from Workday to its own careers site), its
    old records would otherwise stay open forever. Carry each one's history over to the matching
    new record (same requisition number, else same title and location) and drop it; close the rest
    once the new source has been read successfully."""
    n = 0
    for co in companies:
        name = co["name"]
        if name not in results:
            continue
        kinds = {next(iter(src)) for src in co["sources"]} | {"browser"}
        st = results[name][2]
        new_ok = all(x["ok"] for x in st["sources"] if x["kind"] not in ("browser",)) and st["sources"]
        recs = [p for p in out.values() if p["company"] == name]
        orphans = [p for p in recs if p.get("source") not in kinds]
        if not orphans:
            continue
        fresh = [p for p in recs if p.get("source") in kinds]
        by_req = {_req_key(p["id"]): p for p in fresh}
        by_title = {(_title_key(p), (p.get("location") or "").lower()[:20]): p for p in fresh}
        by_title_only = {}
        for p in fresh:
            by_title_only.setdefault(_title_key(p), []).append(p)
        for old in orphans:
            new = by_req.get(_req_key(old["id"])) or by_title.get((_title_key(old), (old.get("location") or "").lower()[:20]))
            if not new and len(by_title_only.get(_title_key(old), [])) == 1:
                new = by_title_only[_title_key(old)][0]
            if new:
                for k in ("first_seen", "posted", "deadline", "deadline_evidence", "classes", "class_evidence"):
                    if old.get(k) and (k == "first_seen" or not new.get(k)):
                        new[k] = old[k]
                new["previous_ids"] = sorted(set(new.get("previous_ids", [])) | {old["id"]} | set(old.get("previous_ids", [])))
                out.pop(old["id"], None)
                n += 1
            elif new_ok and old["status"] == "open":
                old["status"], old["closed_on"] = "closed", today.isoformat()
    return n


def drop_cross_firm_duplicates(postings: dict) -> int:
    """Two tracked firms sometimes share one job board (PGIM and Prudential), so the same role
    is listed twice under different ids. Keep one: the firm named in the title, else the first."""
    from urllib.parse import urlparse
    groups: dict[tuple, list[dict]] = {}
    for p in postings.values():
        if p.get("status") != "open":
            continue
        key = (urlparse(p["url"]).netloc, p["title"].strip().lower(), (p.get("location") or "").strip().lower())
        groups.setdefault(key, []).append(p)
    n = 0
    for ps in groups.values():
        if len({p["company"] for p in ps}) < 2:
            continue
        def score(p):
            first = re.split(r"[\s(/]", p["company"])[0].lower()
            return (first in p["title"].lower(), -len(p["company"]))
        keep = max(ps, key=score)
        for p in ps:
            if p is not keep and p["company"] != keep["company"]:
                postings.pop(p["id"], None)
                n += 1
    return n


def apply_overrides(postings: dict, path: Path) -> int:
    """Hand corrections from overrides.yaml. Returns how many postings changed."""
    try:
        rules = (yaml.safe_load(path.read_text()) or {}).get("overrides") or []
    except FileNotFoundError:
        return 0
    n = 0
    for p in postings.values():
        for r in rules:
            m = r.get("match") or {}
            if not m:
                continue
            if "id" in m and m["id"] != p["id"]:
                continue
            if "url_contains" in m and str(m["url_contains"]) not in p["url"]:
                continue
            if "company" in m and str(m["company"]).lower() != p["company"].lower():
                continue
            if "title_contains" in m and str(m["title_contains"]).lower() not in p["title"].lower():
                continue
            for k, v in (r.get("set") or {}).items():
                if k == "deadline":
                    p["deadline"] = str(v)
                    p["deadline_evidence"] = "Confirmed by hand" + (f" ({r['source']})" if r.get("source") else "") + "."
                elif k == "classes":
                    p["classes"] = sorted(int(x) for x in v)
                    p["class_evidence"] = "Confirmed by hand" + (f" ({r['source']})" if r.get("source") else "") + "."
                elif k == "season":
                    p["season"], p["season_inferred"] = str(v), False
                elif k == "note":
                    p["note"] = str(v)
                elif k == "show":
                    p["force_show"] = bool(v)
                elif k == "hide":
                    p["force_hide"] = str(v)
                elif k == "status" and str(v) == "closed":
                    p["status"] = "closed"
                elif k == "opens":
                    p["opens"] = str(v)
            if r.get("verified"):
                p["verified"] = str(r["verified"])
            if r.get("source"):
                p["verified_source"] = str(r["source"])
            n += 1
    return n


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated company names to run")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--browser", choices=["auto", "on", "off"], default="auto",
                    help="read page-only firms in a headless browser (auto = every 3 hours)")
    args = ap.parse_args(argv)

    started = time.time()
    now = datetime.now(timezone.utc)
    today = now.astimezone(timezone(timedelta(hours=-5))).date()   # US Eastern-ish day boundary
    repo = os.environ.get("GITHUB_REPOSITORY", "local/run")

    companies = yaml.safe_load((ROOT / "companies.yaml").read_text())["companies"]
    if args.only:
        wanted = {n.strip().lower() for n in args.only.split(",")}
        companies = [c for c in companies if c["name"].lower() in wanted or any(w in c["name"].lower() for w in wanted)]

    prev_list = load_json(DATA / "postings.json", {"postings": []})["postings"]
    prev = {p["id"]: p for p in prev_list}
    seen = load_json(DATA / "seen.json", {})
    if seen.pop("_v", None) != PARSER_VERSION:
        seen = {}                         # filter rules changed: re-judge everything once
    prev_status = {c["name"]: c for c in load_json(DATA / "companies.json", {"companies": []})["companies"]}

    s = sources.session(repo)
    budget = Budget(MAX_DETAILS_PER_RUN)
    results = {}
    # Workday boards share one rate limit: give them a time budget and a fresh order every run,
    # so a slow day skips different firms each time instead of the same ones.
    import random
    sources.WD.budget_end = time.monotonic() + float(os.environ.get("WD_BUDGET_MIN", "20")) * 60
    # Workday rotation: the boards checked longest ago go first, a few per run (priority firms
    # every run), so the whole set is covered every couple of hours without tripping rate limits.
    wd = []
    for co in companies:
        old_srcs = prev_status.get(co["name"], {}).get("sources", [])
        for i, src in enumerate(co["sources"]):
            kind, cfg = next(iter(src.items()))
            if kind != "workday":
                continue
            o = old_srcs[i] if i < len(old_srcs) and old_srcs[i].get("kind") == kind else {}
            wd.append((not co.get("priority"), o.get("checked_at") or "", sources.wd_key(cfg)))
    wd.sort()
    n_wd = int(os.environ.get("WD_BOARDS_PER_RUN", "16"))
    wd = [x for x in wd if sources.feed_board(x[2]) is None]      # boards the Mac read recently need no call
    sources.WD.allowed = {k for _, _, k in wd[:n_wd]} | {k for p, _, k in wd if not p}
    write_workday_boards(companies)
    order = list(companies)
    random.shuffle(order)
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(scrape_company, s, co,
                          {k: v for k, v in prev.items() if v["company"] == co["name"]},
                          seen, today, budget): co for co in order}
        for f in as_completed(futs):
            co = futs[f]
            try:
                results[co["name"]] = f.result()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                results[co["name"]] = ({}, {}, {"sources": [{"kind": "?", "ok": False, "error": "crashed"}]})
            got = results[co["name"]]
            print(f"{co['name']}: {len(got[0])} matched "
                  + " ".join(f"[{x['kind']}:{'ok' if x['ok'] else 'ERR'}]" for x in got[2]["sources"]))

    # ---- browser pass for firms whose careers page has no readable feed
    run_state = load_json(DATA / "state.json", {})
    last_browser = run_state.get("last_browser")
    due = not last_browser or (now - datetime.fromisoformat(last_browser)).total_seconds() > 170 * 60
    use_browser = args.browser == "on" or (args.browser == "auto" and due)
    if use_browser and browser.available():
        targets = [(co["name"], next(iter(src.values()))["url"]) for co in companies
                   for src in co["sources"] if "page" in src and co["name"] in results]
        # postings already read recently (or already ruled out) don't need re-rendering
        skip = {pid for pid, p in prev.items() if p.get("v") == PARSER_VERSION and p.get("detail_at")
                and (today - date.fromisoformat(p["detail_at"])).days < REFRESH_DAYS} | set(seen)
        t0 = time.time()
        crawled = browser.crawl(targets, skip)
        run_state["last_browser"] = now.isoformat(timespec="seconds")
        print(f"\nBrowser pass: {len(targets)} pages in {time.time() - t0:.0f}s")
        for co in companies:
            if co["name"] not in crawled:
                continue
            jobs, err = crawled[co["name"]]
            found, rejected, st = results[co["name"]]
            bst = {"kind": "browser", "ok": err is None}
            if err:
                bst["error"] = err
            else:
                bst["listed"] = len(jobs)
                old = {k: v for k, v in prev.items() if v["company"] == co["name"]}
                for j in jobs:
                    rec = handle_job(j, co, old.get(j.id), seen, today, budget, rejected)
                    if rec:
                        found[j.id] = rec
                bst["matched"] = sum(1 for p in found.values() if p["source"] == "browser")
            st["sources"].append(bst)
            print(f"  {co['name']}: browser {'ERR ' + err[:80] if err else str(bst['listed']) + ' links, ' + str(bst['matched']) + ' matched'}")

    # ---- merge
    out: dict[str, dict] = {}
    for p in prev.values():
        if args.only and p["company"] not in results:
            out[p["id"]] = p
    run_companies = {c["name"]: c for c in companies}
    for name, (found, rejected, st) in results.items():
        for k, v in rejected.items():
            seen[k] = today.isoformat()
        # a posting only counts as missing when every source of its kind was read this run
        ok_kinds = {x["kind"] for x in st["sources"]
                    if all(y["ok"] for y in st["sources"] if y["kind"] == x["kind"])}
        for pid, p in found.items():
            if pid in out and out[pid]["company"] != name:
                continue                  # same posting reached through two firms' feeds: keep one
            out[pid] = p
        for p in prev.values():
            if p["id"] in out and out[p["id"]]["company"] != p["company"]:
                continue                  # same posting already kept under another firm
            if p.get("source") == "browser" and browser.is_cta(browser.clean_title(p["title"])):
                continue                  # a "Learn more"-style button, not a role: drop it
            if p["company"] != name or p["id"] in found or p["id"] in rejected:
                continue                  # rejected = no longer matches the filters: drop it
            p = dict(p)
            if p["source"] in ok_kinds and p["status"] == "open":
                p["misses"] = p.get("misses", 0) + 1
                if p["misses"] >= CLOSE_AFTER_MISSES:
                    p["status"] = "closed"
                    p["closed_on"] = today.isoformat()
            out[p["id"]] = p

    migrate_switched_sources(out, results, companies, today)
    cutoff = (today - timedelta(days=KEEP_CLOSED_DAYS)).isoformat()
    out = {k: v for k, v in out.items() if not (v["status"] == "closed" and v.get("closed_on", "9") < cutoff)}
    seen = {k: v for k, v in seen.items() if v >= cutoff}

    # ---- company status
    all_companies = yaml.safe_load((ROOT / "companies.yaml").read_text())["companies"]
    status_out = []
    for co in all_companies:
        old = prev_status.get(co["name"], {})
        if co["name"] not in results:
            if old:
                status_out.append(old)
            continue
        st = results[co["name"]][2]
        rec = {k: co.get(k) for k in ("name", "type", "focus", "hq", "careers", "domain")}
        rec["tracks"] = co.get("tracks") or ["wealth"]
        rec["verified"] = bool(co.get("verified"))
        rec["open"] = sum(1 for p in out.values() if p["company"] == co["name"] and p["status"] == "open")
        srcs = []
        old_srcs = old.get("sources", [])
        for i, (x, src) in enumerate(zip(st["sources"], co["sources"])):
            kind, cfg = next(iter(src.items()))
            d = {"kind": kind, "ok": x["ok"]}
            prev_src = old_srcs[i] if i < len(old_srcs) and old_srcs[i].get("kind") == kind else {}
            if x.get("skipped"):
                # not checked this run: keep the last real result
                d.update({k: prev_src[k] for k in ("ok", "fail_streak", "error", "checked_at") if k in prev_src})
                d["ok"] = prev_src.get("ok", True)
                d["skipped"] = True
                srcs.append(d)
                continue
            d["fail_streak"] = 0 if x["ok"] else prev_src.get("fail_streak", 0) + 1
            d["checked_at"] = now.isoformat(timespec="minutes") if x["ok"] else prev_src.get("checked_at")
            if not x["ok"]:
                d["error"] = x.get("error")
            if kind == "page":
                d["url"] = cfg["url"]
                old_src = next((o for o in old.get("sources", []) if o.get("url") == cfg["url"]), {})
                if x["ok"]:
                    d["hash"] = x["hash"]
                    d["links"] = x["links"]
                    changed = old_src.get("hash") and old_src.get("hash") != x["hash"]
                    d["changed_on"] = today.isoformat() if changed else old_src.get("changed_on")
                else:
                    for k in ("hash", "links", "changed_on"):
                        if old_src.get(k):
                            d[k] = old_src[k]
            srcs.append(d)
        for x in st["sources"][len(co["sources"]):]:
            srcs.append({k: x.get(k) for k in ("kind", "ok", "error", "listed", "matched") if x.get(k) is not None})
        if not any(x["kind"] == "browser" for x in srcs):     # keep last browser result between passes
            srcs += [x for x in old.get("sources", []) if x.get("kind") == "browser"]
        rec["sources"] = srcs
        rec["last_ok"] = today.isoformat() if any(x["ok"] for x in srcs) else old.get("last_ok")
        status_out.append(rec)

    drop_cross_firm_duplicates(out)
    n_fixed = apply_overrides(out, ROOT / "overrides.yaml")
    if n_fixed:
        print(f"Applied hand corrections to {n_fixed} postings")
    for p in out.values():               # programs whose season already ended
        if p["status"] == "open" and parse.is_stale_season(p.get("season"), today):
            p["status"], p["closed_on"] = "closed", today.isoformat()
    for p in out.values():               # cheap to recompute: keeps old records current too
        p["regions"] = parse.regions(p.get("location", ""), p.get("title", ""))
        p["states"] = parse.states(p.get("location", ""), p.get("title", ""))
        key, display = parse.group_key(p.get("title", ""))
        p["group"] = f"{p['company']}|{key}"
        p["group_title"] = display
        if p.get("level") == "Graduate/MBA":
            p["classes"] = []            # MBA "graduating 2028" isn't the undergrad Class of 2028
        elif p.get("classes") and p.get("season") and p["season"][-4:].isdigit():
            lo = int(p["season"][-4:]) + (1 if p["season"].startswith("Fall") else 0)
            p["classes"] = [c for c in p["classes"] if lo <= c <= lo + 3] or p["classes"]
        p["hide"] = None if p.get("force_show") else (p.get("force_hide") or parse.hide_reason(p))
    postings = sorted(out.values(), key=lambda p: (p["status"] != "open", p["company"], p["title"]))
    dump(DATA / "postings.json", {"postings": postings})
    dump(DATA / "companies.json", {"companies": status_out})
    dump(DATA / "seen.json", {"_v": PARSER_VERSION, **seen})
    dump(DATA / "state.json", run_state)
    try:
        feeds.write_feeds(postings, DATA, today)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    try:
        early.build(ROOT, DATA, postings, status_out, today)
    except Exception:  # noqa: BLE001 - a bad edit to early_programs.yaml shouldn't stop the postings update
        traceback.print_exc()
    # volatile run info: deployed with the site but not committed
    dump(DATA / "run.json", {
        "updated_at": now.isoformat(timespec="seconds"),
        "seconds": round(time.time() - started, 1),
        "open": sum(1 for p in postings if p["status"] == "open"),
        "companies": len(status_out),
        "sources_ok": sum(1 for c in status_out for x in c["sources"] if x["ok"]),
        "sources_total": sum(len(c["sources"]) for c in status_out),
        "repo": repo,
        "workday": {"calls": sources.WD.calls, "refused": sources.WD.refused,
                    "feed_generated": sources.workday_feed().get("generated_at"),
                    "feed_boards_fresh": sum(1 for k in (sources.workday_feed().get("boards") or {}) if sources.feed_board(k))},
    })
    print(f"\nDone in {time.time()-started:.0f}s: {sum(1 for p in postings if p['status']=='open')} open postings, "
          f"{len(postings)} total. Details budget left: {budget.n}. "
          f"Workday calls {sources.WD.calls}, refused {sources.WD.refused}")


if __name__ == "__main__":
    main()
