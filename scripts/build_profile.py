#!/usr/bin/env python3
"""Rebuild the self-updating parts of my GitHub profile README.

Usage:
  python3 scripts/build_profile.py              # live data
  python3 scripts/build_profile.py --fixtures F # data from a JSON file (for testing)
  python3 scripts/build_profile.py --suggest    # add new public repos to projects.json

The projects on the map live in scripts/projects.json:
  projects  name (the label), repo (optional), posts (blog post slugs)
  ignore    repos that should never be suggested for the map
  since     only repos created on or after this date are suggested

--suggest looks for public repos that are in neither list, adds them to
"projects" and writes a pull request body to the file named by --pr-body.
.github/workflows/new-projects.yml runs it and opens the pull request.

Updates, in place:
- README.md sections between <!-- NAME:START --> and <!-- NAME:END -->:
  BLOG-POSTS, GISTS, REPOS
- assets/map-dark.svg, assets/map-light.svg: a mind map of projects and posts

Environment (optional; a section is left alone if its data can't be fetched):
  GITHUB_TOKEN     raises the GitHub API rate limit

The music card is live, from https://github.com/benkelly/now-playing-card.

Standard library only.
"""
import argparse
import html
import json
import math
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
ASSETS = ROOT / "assets"

GITHUB_USER = "benkelly"
BLOG_RSS = "https://blog.benjamin.ie/api/rss"
SKIP_REPOS = {"benkelly"}  # this repo

# Projects on the map, and which blog posts belong to each (by slug).
# Posts linked there always appear on the map, however old.
PROJECTS_FILE = ROOT / "scripts" / "projects.json"
PROJECTS = json.loads(PROJECTS_FILE.read_text())["projects"]
MAP_MAX_POSTS = 8   # linked posts first, then the newest others, up to this many
MAP_NAME_MAX = 19   # longest project label that fits left of its dot
# Words in a repo name that say nothing about which post it belongs to.
GENERIC_WORDS = {"demo", "template", "card", "pipeline", "addons", "plugin", "tool", "tools", "test", "docs"}

THEMES = {
    "dark": {"bg": "#0e0f11", "panel": "#16181b", "gold": "#d4a94b", "silver": "#b8bec7",
             "line": "#34373c", "text": "#e8e6e1", "muted": "#8a8f98"},
    "light": {"bg": "#fafaf7", "panel": "#f1f0ec", "gold": "#9a7425", "silver": "#5f6670",
              "line": "#d6d4ce", "text": "#1c1c1c", "muted": "#6b6f76"},
}
FONT = "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif"


# ---------- fetching ----------

def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "benkelly-profile-readme", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def github(path, auth=True):
    headers = {"Accept": "application/vnd.github+json"}
    # The Actions token can't read gists (403), so gists go unauthenticated.
    if auth and os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    return json.loads(get(f"https://api.github.com{path}", headers))


def blog_posts():
    posts = []
    for item in ET.fromstring(get(BLOG_RSS)).iter("item"):
        link = (item.findtext("link") or "").strip().rstrip("/")
        title = (item.findtext("title") or "").strip()
        when = item.findtext("pubDate")
        # Posts live at /<slug> (they used to be /blog/<slug>); the feed also
        # carries gists, which are skipped.
        m = re.fullmatch(r"https://blog\.benjamin\.ie/(?:blog/)?([\w-]+)", link)
        if not m or not title or not when:
            continue
        slug = m.group(1)
        if slug == "hello-world":
            continue
        posts.append({"title": title, "url": link, "slug": slug,
                      "date": parsedate_to_datetime(when).date().isoformat()})
    posts.sort(key=lambda p: p["date"], reverse=True)
    return posts


def gists(n=4):
    out = []
    for g in github(f"/users/{GITHUB_USER}/gists?per_page=30", auth=False):
        if not g.get("public"):
            continue
        files = list(g.get("files", {}))
        out.append({"title": (g.get("description") or "").strip() or (files[0] if files else g["id"][:8]),
                    "url": g["html_url"], "date": g["created_at"][:10]})
    out.sort(key=lambda g: g["date"], reverse=True)
    return out[:n]


def repos(n=5):
    out = []
    for r in github(f"/users/{GITHUB_USER}/repos?sort=pushed&type=owner&per_page=50"):
        if r.get("private") or r.get("fork") or r.get("archived") or r["name"] in SKIP_REPOS:
            continue
        out.append({"name": r["name"], "url": r["html_url"], "desc": (r.get("description") or "").strip(),
                    "lang": r.get("language") or "", "date": r["pushed_at"][:10]})
    return out[:n]


def all_repos():
    """Every public repo of mine that could be a project, oldest first."""
    out, page = [], 1
    while True:
        batch = github(f"/users/{GITHUB_USER}/repos?type=owner&sort=created&direction=asc&per_page=100&page={page}")
        for r in batch:
            if r.get("private") or r.get("fork") or r.get("archived"):
                continue
            out.append({"name": r["name"], "url": r["html_url"], "desc": (r.get("description") or "").strip(),
                        "homepage": (r.get("homepage") or "").strip(), "created": r["created_at"][:10]})
        if len(batch) < 100:
            return out
        page += 1


# ---------- new projects ----------

def guess_posts(repo, posts):
    """Slugs of the posts that look like they are about this repo."""
    words = {w for w in re.split(r"[^a-z0-9]+", repo["name"].lower()) if len(w) >= 4} - GENERIC_WORDS
    home = repo["homepage"].rstrip("/")
    return [p["slug"] for p in posts
            if (home and home == p["url"]) or words & set(p["slug"].lower().split("-"))]


def suggest(repos_, posts, pr_body):
    """Add new public repos to projects.json. Returns how many were added."""
    data = json.loads(PROJECTS_FILE.read_text())
    known = {s.lower() for s in data.get("ignore", [])}
    for proj in data["projects"]:
        known |= {proj["name"].lower(), proj.get("repo", "").lower()}
    new = [r for r in repos_ if r["name"].lower() not in known and r["created"] >= data.get("since", "")]
    if not new:
        print("no new projects")
        return 0

    lines = ["These public repos are new and not on the profile map yet. "
             "This pull request adds them to `scripts/projects.json`.", ""]
    for r in new:
        slugs = guess_posts(r, posts or [])
        data["projects"].append({"name": r["name"], "repo": r["name"], "posts": slugs})
        line = f"- [{md(r['name'])}]({r['url']})"
        if r["desc"]:
            line += f": {md(r['desc'])}"
        if slugs:
            line += " (linked to " + ", ".join(f"`{s}`" for s in slugs) + ")"
        if len(r["name"]) > MAP_NAME_MAX:
            line += f". The name is too long for the map, so give it a shorter `name` ({MAP_NAME_MAX} characters at most)."
        lines.append(line)
    lines += ["", "Before you merge:", "",
              "- To keep a repo off the map, move its name from `projects` to `ignore`. "
              "If you just delete it, or close this pull request, it will be suggested again.",
              "- Check the `posts` for each one. They are guesses from the repo name and homepage.",
              "", "The map redraws itself once this is merged."]

    # One project per line, like the file is written by hand.
    rows = ",\n".join("    " + json.dumps(p, ensure_ascii=False) for p in data["projects"])
    head = "".join(f"  {json.dumps(k)}: {json.dumps(v)},\n" for k, v in data.items() if k not in ("projects", "ignore"))
    PROJECTS_FILE.write_text(f'{{\n{head}  "projects": [\n{rows}\n  ],\n'
                             f'  "ignore": {json.dumps(data.get("ignore", []))}\n}}\n')
    if pr_body:
        Path(pr_body).write_text("\n".join(lines) + "\n")
    print("added: " + ", ".join(r["name"] for r in new))
    return len(new)


# ---------- README sections ----------

def md(s):
    return re.sub(r"([\[\]|])", r"\\\1", s)


def short_date(iso):
    return datetime.fromisoformat(iso).strftime("%d %b %Y")


def replace_section(text, name, body):
    start, end = f"<!-- {name}:START -->", f"<!-- {name}:END -->"
    if start not in text or end not in text:
        return text
    before, rest = text.split(start, 1)
    _, after = rest.split(end, 1)
    return f"{before}{start}\n{body}\n{end}{after}"


def render_posts(items):
    return "\n".join(f"- [{md(p['title'])}]({p['url']}) · {short_date(p['date'])}" for p in items)


def render_gists(items):
    return "\n".join(f"- [{md(g['title'])}]({g['url']}) · {short_date(g['date'])}" for g in items)


def render_repos(items):
    rows = ["| Repo | What | Pushed |", "| --- | --- | --- |"]
    for r in items:
        what = md(r["desc"]) or "—"
        if r["lang"]:
            what += f" <sub>{html.escape(r['lang'])}</sub>"
        rows.append(f"| [{md(r['name'])}]({r['url']}) | {what} | {short_date(r['date'])} |")
    return "\n".join(rows)


# ---------- SVGs ----------

def esc(s):
    return html.escape(s, quote=True)


def trim(s, n):
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def map_svg(theme, posts):
    # 520 wide with 15px text, so it stays readable when GitHub shrinks it on a
    # phone. Projects in a column on the left, posts on the right, me between.
    c = THEMES[theme]
    W = 520
    linked = {s for proj in PROJECTS for s in proj["posts"]}
    keep = [p for p in posts if p["slug"] in linked]
    keep += [p for p in posts if p["slug"] not in linked][: max(0, MAP_MAX_POSTS - len(keep))]
    posts = sorted(keep, key=lambda p: p["date"], reverse=True)
    left = [trim(p["name"], MAP_NAME_MAX) for p in PROJECTS]
    right = [trim(p["title"].split(":")[0], 24) for p in posts]
    post_slugs = [p["slug"] for p in posts]
    rows = max(len(left), len(right))
    top, step = 72, 46
    H = top + (rows - 1) * step + 40
    lx, rx, cx = 168, 300, 234
    cy = top + (rows - 1) * step / 2

    def column(count):
        # Centre a shorter column against the longer one.
        offset = (rows - count) * step / 2
        return [top + offset + i * step for i in range(count)]

    lpos = [(lx, y) for y in column(len(left))]
    rpos = [(rx, y) for y in column(len(right))]

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H:.0f}" viewBox="0 0 {W} {H:.0f}" '
        f'role="img" aria-label="Map of my projects and posts">',
        f'<rect width="{W}" height="{H:.0f}" rx="16" fill="{c["bg"]}"/>',
        f'<g font-family="{FONT}">',
    ]
    for x, y in lpos + rpos:
        parts.append(f'<path d="M{cx},{cy:.1f} C{(cx + x) / 2:.1f},{cy:.1f} {(cx + x) / 2:.1f},{y:.1f} {x},{y:.1f}" '
                     f'fill="none" stroke="{c["line"]}" stroke-width="1.4"/>')
    # Each project to its post: a dashed gold arc around the outside.
    for i, proj in enumerate(PROJECTS):
        for slug in proj["posts"]:
            if slug not in post_slugs:
                continue
            (x1, y1), (x2, y2) = lpos[i], rpos[post_slugs.index(slug)]
            parts.append(f'<path d="M{x1},{y1:.1f} C{x1 + 40},{y1 - 22:.1f} {x2 - 40},{y2 - 22:.1f} {x2},{y2:.1f}" '
                         f'fill="none" stroke="{c["gold"]}" stroke-opacity="0.45" stroke-width="1.2" '
                         f'stroke-dasharray="3 4"/>')
    parts += [
        f'<circle cx="{cx}" cy="{cy:.1f}" r="22" fill="{c["gold"]}" fill-opacity="0.14"/>',
        f'<circle cx="{cx}" cy="{cy:.1f}" r="8" fill="{c["gold"]}"/>',
    ]
    for (x, y), label in zip(lpos, left):
        parts += [f'<circle cx="{x}" cy="{y:.1f}" r="6" fill="{c["gold"]}"/>',
                  f'<text x="{x - 14}" y="{y + 5:.1f}" text-anchor="end" font-size="15" '
                  f'fill="{c["text"]}">{esc(label)}</text>']
    for (x, y), label in zip(rpos, right):
        parts += [f'<circle cx="{x}" cy="{y:.1f}" r="5" fill="{c["silver"]}"/>',
                  f'<text x="{x + 14}" y="{y + 5:.1f}" font-size="15" fill="{c["text"]}">{esc(label)}</text>']
    parts += [
        f'<text x="{lx - 14}" y="36" text-anchor="end" font-size="12" fill="{c["gold"]}" letter-spacing="1.5">PROJECTS</text>',
        f'<text x="{rx + 14}" y="36" font-size="12" fill="{c["silver"]}" letter-spacing="1.5">WRITING</text>',
        "</g></svg>",
    ]
    return "\n".join(parts) + "\n"


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", help="JSON file with posts, gists and repos, instead of fetching")
    ap.add_argument("--suggest", action="store_true", help="add new public repos to projects.json, and stop")
    ap.add_argument("--pr-body", help="with --suggest: write the pull request text to this file")
    args = ap.parse_args()

    if args.fixtures:
        data = json.loads(Path(args.fixtures).read_text())
        sources = {k: (lambda v=v: v) for k, v in data.items()}
    else:
        sources = {"posts": blog_posts, "gists": gists, "repos": repos, "all_repos": all_repos}

    if args.suggest:
        # No try/except here: if GitHub can't be reached the run should fail,
        # not report "no new projects". A broken blog only costs the post guesses.
        try:
            posts = sources["posts"]()
        except Exception as e:
            print(f"no post guesses: {e}", file=sys.stderr)
            posts = []
        suggest(sources["all_repos"](), posts, args.pr_body)
        return

    def fetch(name):
        try:
            return sources[name]()
        except Exception as e:  # one broken source shouldn't stop the others
            print(f"skipping {name}: {e}", file=sys.stderr)
            return None

    text = README.read_text()
    ASSETS.mkdir(exist_ok=True)

    posts = fetch("posts")
    if posts:
        text = replace_section(text, "BLOG-POSTS", render_posts(posts[:5]))
        for theme in THEMES:
            (ASSETS / f"map-{theme}.svg").write_text(map_svg(theme, posts))
    g = fetch("gists")
    if g:
        text = replace_section(text, "GISTS", render_gists(g))
    r = fetch("repos")
    if r:
        text = replace_section(text, "REPOS", render_repos(r))

    README.write_text(text)
    print("done")


if __name__ == "__main__":
    main()
