#!/usr/bin/env python3
"""AI Radar: daily digest from Hugging Face, GitHub and arXiv. Standard library only."""
import argparse
import datetime as dt
import email.utils
import html
import json
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
SEEN = ROOT / "seen.json"
DATA = ROOT / "data"
ATOM = "{http://www.w3.org/2005/Atom}"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ai-radar"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read(5_000_000)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def query(base, **params):
    return base + "?" + urllib.parse.urlencode(params)


def clean(text, limit=220):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def matches(text, keywords):
    return any(re.search(r"\b" + re.escape(k) + r"s?\b", text, re.I) for k in keywords)


def hf_models(cfg):
    items = {}
    for params in cfg["hf_searches"]:
        url = query("https://huggingface.co/api/models", limit=cfg["limit"], full="true", **params)
        for m in json.loads(fetch(url)):
            tags = m.get("tags") or []
            lic = next((t[8:] for t in tags if t.startswith("license:")), "not tagged")
            items[m["id"]] = {
                "title": m["id"],
                "url": "https://huggingface.co/" + urllib.parse.quote(m["id"]),
                "info": f"likes {m.get('likes', 0)} | downloads {m.get('downloads', 0)} | license {lic}",
                "text": "",
            }
    return list(items.values())


def github_repos(cfg):
    since = (dt.date.today() - dt.timedelta(days=cfg["github_days"])).isoformat()
    items = {}
    for q in cfg["github_queries"]:
        url = query("https://api.github.com/search/repositories", q=f"{q} created:{cfg['date']}" if cfg.get("date") else f"{q} created:>{since}",
                    sort="stars", order="desc", per_page=cfg["limit"])
        for r in json.loads(fetch(url))["items"]:
            lic = (r.get("license") or {}).get("spdx_id") or "none detected"
            items[r["full_name"]] = {
                "title": r["full_name"],
                "url": r["html_url"],
                "info": f"stars {r['stargazers_count']} | license {lic}",
                "text": clean(r.get("description")),
            }
        time.sleep(7)  # unauthenticated search is limited to 10 requests a minute
    return list(items.values())


def paper(arxiv_id, title, summary, info):
    return {
        "title": clean(title, 160),
        "url": "https://www.alphaxiv.org/abs/" + urllib.parse.quote(arxiv_id),
        "info": info,
        "text": clean(summary, 320),
    }


def arxiv_papers(cfg):
    search = cfg["arxiv_query"]
    if cfg.get("date"):
        d = cfg["date"].replace("-", "")
        search = f"({search}) AND submittedDate:[{d}0000 TO {d}2359]"
    url = query("https://export.arxiv.org/api/query", search_query=search,
                sortBy="submittedDate", sortOrder="descending", max_results=300)
    found = {topic: [] for topic in cfg["topics"]}
    for e in ET.fromstring(fetch(url)).findall(ATOM + "entry"):
        title = e.findtext(ATOM + "title", "")
        summary = e.findtext(ATOM + "summary", "")
        # first matching topic wins; title matches count before abstract matches
        topic = next((t for text in (title, summary) for t, words in cfg["topics"].items()
                      if matches(text, words)), None)
        if topic and len(found[topic]) < cfg["papers_per_topic"]:
            arxiv_id = e.findtext(ATOM + "id", "").split("/abs/")[-1]
            code = " | mentions GitHub" if "github" in summary.lower() else ""
            date = e.findtext(ATOM + "published", "")[:10]
            found[topic].append(paper(arxiv_id, title, summary, f"{topic} | {date}{code}"))
    return [item for items in found.values() for item in items]


def entry_date(e):
    raw = e.findtext("pubDate") or e.findtext(ATOM + "published") or e.findtext(ATOM + "updated") or ""
    try:
        return email.utils.parsedate_to_datetime(raw).date().isoformat()
    except (TypeError, ValueError):
        return raw[:10]


def reddit(cfg):
    """Links only: Reddit ended its RSS feeds in November 2026, so posts cannot be fetched."""
    return [{"title": f"r/{name}: top posts today", "url": f"https://www.reddit.com/r/{name}/top/?t=day",
             "info": "Reddit link | opens in your browser", "text": ""} for name in cfg["subreddits"]]


def news(cfg):
    items, failed = [], []
    wanted = cfg.get("date")
    if wanted:
        since = int(dt.datetime.fromisoformat(wanted).replace(tzinfo=dt.timezone.utc).timestamp())
        until = since + 86400
    else:
        since, until = int(time.time()) - 2 * 86400, int(time.time()) + 3600
    try:
        url = query("https://hn.algolia.com/api/v1/search", tags="story", hitsPerPage=200,
                    numericFilters=f"created_at_i>={since},created_at_i<{until},points>50")
        hits = [h for h in json.loads(fetch(url))["hits"] if matches(h.get("title") or "", cfg["news_keywords"])]
        for h in sorted(hits, key=lambda h: h["points"], reverse=True)[: cfg["limit"] * 2]:
            discussion = f"https://news.ycombinator.com/item?id={h['objectID']}"
            link = h.get("url") or ""
            items.append({"title": clean(h["title"], 160),
                          "url": link if link.startswith("https://") else discussion,
                          "info": f"Hacker News | points {h['points']} | comments {h.get('num_comments', 0)}",
                          "text": ""})
    except Exception as exc:
        failed.append(f"Hacker News: {exc}")
    for name, feed in cfg["news_feeds"].items():
        try:
            root = ET.fromstring(fetch(feed))
            entries = root.findall(".//item") or root.findall(ATOM + "entry")
            if wanted:
                entries = [e for e in entries if entry_date(e) == wanted]
            for e in entries[: cfg["posts_per_feed"]]:
                link = e.findtext("link") or ""
                if not link:
                    node = e.find(ATOM + "link")
                    link = node.get("href", "") if node is not None else ""
                title = e.findtext("title") or e.findtext(ATOM + "title") or ""
                date = e.findtext("pubDate") or e.findtext(ATOM + "updated") or ""
                items.append({"title": clean(title, 160), "url": link.strip(),
                              "info": f"{name} | {clean(date, 16)}", "text": ""})
        except Exception as exc:
            failed.append(f"{name}: {exc}")
    if failed:
        print("News sources failed:", "; ".join(failed))
        items.append({"title": "Some news sources failed today", "url": "#",
                      "info": clean("; ".join(failed)), "text": ""})
    return items


def hf_daily_papers(cfg):
    items = []
    for row in json.loads(fetch(query("https://huggingface.co/api/daily_papers", limit=50,
                                      **({"date": cfg["date"]} if cfg.get("date") else {})))):
        p = row["paper"]
        items.append(paper(p["id"], p["title"], p.get("summary"), f"upvotes {p.get('upvotes', 0)}"))
    items.sort(key=lambda i: int(i["info"].split()[1]), reverse=True)
    return items[: cfg["limit"]]


SOURCES = [
    ("AI news", news),
    ("New papers by topic (arXiv, opens on alphaXiv)", arxiv_papers),
    ("Popular AI papers today (Hugging Face)", hf_daily_papers),
    ("Models (Hugging Face)", hf_models),
    ("New repositories (GitHub)", github_repos),
    ("Reddit (quick links)", reddit),
]


def candidates(items, limit=5):
    """Unseen items first, and among them those that point to code."""
    usable = [i for i in items if i["url"].startswith("https://")]
    return sorted(usable, key=lambda i: (not i["new"], "GitHub" not in i["info"]))[:limit]


def top_news(items):
    """Three headlines: one blog post and the two biggest Hacker News stories."""
    usable = [i for i in items if i["url"].startswith("https://")]
    stories = [i for i in usable if i["info"].startswith("Hacker News")]
    posts = [i for i in usable if not i["info"].startswith("Hacker News")]
    chosen = posts[:1] + stories[:2]
    return chosen + [i for i in usable if i not in chosen][: 3 - len(chosen)]


def day_data(today, sections, errors):
    news_items, papers, repos = sections[0][1], sections[1][1], sections[4][1]

    def cards(items):
        return [{"title": i["title"], "url": i["url"] if i["url"].startswith("https://") else "",
                 "info": i["info"], "text": i["text"], "new": i["new"]}
                for i in sorted(items, key=lambda i: not i["new"])]

    names = ["News", "Papers", "Popular", "Models", "Projects", "Reddit"]
    data = {
        "day": today,
        "errors": errors,
        "tabs": [{"name": n, "title": title, "items": cards(items)} for n, (title, items) in zip(names, sections)],
        "steps": [
            {"key": "skim", "label": "Skim a headline", "min": 5,
             "hint": "The title is enough. Open it only if it pulls you in.", "items": cards(top_news(news_items))},
            {"key": "read", "label": "Read one summary", "min": 10,
             "hint": "Then say in one sentence what it does.", "items": cards(candidates(papers))},
            {"key": "try", "label": "Peek at one project", "min": 15,
             "hint": "Only read the README. Check the code before running it.", "items": cards(candidates(repos))},
        ],
    }
    return data


def build_page(keep_days):
    files = sorted(DATA.glob("????-??-??.json"))[-keep_days:]
    days = {f.stem: json.loads(f.read_text()) for f in files}
    # "<" is escaped so that text from the internet cannot close the data block
    payload = json.dumps({"latest": max(days), "days": days}).replace("<", "\\u003c")
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "latest.html").write_text((ROOT / "page.html").read_text().replace("__DATA__", payload))


def collect(cfg, seen, date):
    """Fetch one day. A past date skips sources that cannot look back, and leaves seen.json alone."""
    past = date != dt.date.today().isoformat()
    cfg = {**cfg, "date": date if past else None}
    sections, errors = [], []
    for name, source in SOURCES:
        try:
            items = [] if past and source is hf_models else source(cfg)
        except Exception as exc:
            items = []
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
        for i in items:
            # "new" means first seen today, so rerunning on the same day keeps the badges
            i["new"] = not past and source is not reddit and seen.setdefault(i["url"], date) == date
        sections.append((name.replace(" today", "") if past else name, items))
    if not any(items for (_, items), (_, source) in zip(sections, SOURCES) if source is not reddit):
        raise RuntimeError("All sources failed: " + "; ".join(errors))
    DATA.mkdir(exist_ok=True)
    (DATA / f"{date}.json").write_text(json.dumps(day_data(date, sections, errors)))
    for name, items in sections:
        print(f"{date} {name}: {len(items)} items")
    for e in errors:
        print("ERROR", e)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=dt.date.fromisoformat, help="fetch one past day, YYYY-MM-DD")
    parser.add_argument("--backfill", type=int, metavar="N", help="fetch the N days before today that are missing")
    args = parser.parse_args()
    cfg = json.loads((ROOT / "config.json").read_text())
    seen = json.loads(SEEN.read_text()) if SEEN.exists() else {}
    today = dt.date.today()
    if args.backfill:
        dates = [today - dt.timedelta(days=n) for n in range(1, args.backfill + 1)]
        dates = [d for d in dates if not (DATA / f"{d}.json").exists()]
    else:
        dates = [args.date or today]
    for n, date in enumerate(dates):
        if n:
            time.sleep(10)  # be gentle with the free services
        try:
            collect(cfg, seen, date.isoformat())
        except RuntimeError as exc:
            if len(dates) == 1:
                raise SystemExit(str(exc))
            print(date, exc)
    SEEN.write_text(json.dumps(seen, indent=1))
    build_page(cfg["keep_days"])
    print("Report:", REPORTS / "latest.html")
    if not (args.date or args.backfill) and shutil.which("notify-send"):
        subprocess.run(["notify-send", "AI Radar is ready", "3 small steps for today. Start with 5 minutes."], check=False)


if __name__ == "__main__":
    main()
