#!/usr/bin/env python3
"""Build a static Stremio catalogue of Adult Swim series into ./public"""
import json, os, re, shutil, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

PAGE = "List_of_programs_broadcast_by_Adult_Swim"
WIKI = "https://en.wikipedia.org/w/api.php"
DATA = "https://www.wikidata.org/w/api.php"
CINEMETA = "https://v3-cinemeta.strem.io"
# Wikimedia asks scripts to identify themselves with a way to get in touch
REPO = os.environ.get("GITHUB_REPOSITORY", "local/adultswim")
UA = {"User-Agent": f"adultswim-stremio-addon/1.0 (https://github.com/{REPO})"}

def get(url, **params):
    if params:
        url += "?" + urllib.parse.urlencode({**params, "format": "json"})
    for attempt in range(8):
        if params:
            time.sleep(2)  # go gently on Wikipedia and Wikidata
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                data = json.load(r)
            if data.get("error", {}).get("code") != "maxlag":
                return data
            wait = 10
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == 7:
                raise
            after = e.headers.get("Retry-After", "")
            wait = int(after) if after.isdigit() else 15 * (attempt + 1)
        except Exception:
            if attempt == 7:
                raise
            wait = 5
        wait = min(wait, 300)
        print(f"Server busy, waiting {wait}s", flush=True)
        time.sleep(wait)
    raise RuntimeError("Gave up: the server stayed busy")

class Tables(HTMLParser):
    """Collects each wikitable as rows of cells: {text, link, rs, cs}"""
    def __init__(self):
        super().__init__()
        self.tables, self.cell, self.inside, self.skip = [], None, False, []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.skip:
            if tag == self.skip[0]: self.skip.append(tag)
        elif tag == "style" or (tag == "sup" and "reference" in (a.get("class") or "")):
            self.skip = [tag]
        elif tag == "table" and "wikitable" in (a.get("class") or ""):
            self.tables.append([]); self.inside = True
        elif self.inside and tag == "tr":
            self.tables[-1].append([])
        elif self.inside and tag in ("td", "th") and self.tables[-1]:
            self.cell = {"text": "", "link": None, "rs": int(a.get("rowspan") or 1), "cs": int(a.get("colspan") or 1)}
            self.tables[-1][-1].append(self.cell)
        elif self.cell and tag == "a" and not self.cell["link"]:
            href = a.get("href") or ""
            if href.startswith("/wiki/"):
                self.cell["link"] = urllib.parse.unquote(href[6:].split("#")[0]).replace("_", " ")
    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]: self.skip.pop()
        elif tag == "table": self.inside, self.cell = False, None
        elif tag in ("td", "th"): self.cell = None
    def handle_data(self, data):
        if self.cell and not self.skip: self.cell["text"] += data

def grid(rows):
    """Expand rowspan/colspan so every row has every column."""
    out, carry = [], {}
    for cells in rows:
        row, col, queue = [], 0, list(cells)
        while queue or col in carry:
            if col in carry:
                cell, left = carry.pop(col)
                row.append(cell)
                if left > 1: carry[col] = (cell, left - 1)
                col += 1
            else:
                cell = queue.pop(0)
                for _ in range(cell["cs"]):
                    row.append(cell)
                    if cell["rs"] > 1: carry[col] = (cell, cell["rs"] - 1)
                    col += 1
        out.append(row)
    return out

def parse_shows(html):
    parser = Tables(); parser.feed(html)
    shows, seen = [], set()
    for table in map(grid, parser.tables):
        if not table: continue
        head = [c["text"].strip().lower() for c in table[0]]
        cols = " | ".join(head)
        if not head or head[0] != "title" or "scheduled" in cols:
            continue
        # The column names tell the sections apart; specials, pilots, films and web shows are skipped
        if "adult swim premiere" in cols or "adult swim air dates" in cols:
            group = "acquired"
        elif "premiere date" in cols:
            group = "originals"
        else:
            continue
        for row in table[1:]:
            if len(row) < 2: continue
            title = re.sub(r"[†←*]|\(seasons?[^)]*\)", "", row[0]["text"]).strip().strip('"“”')
            if not title or title in seen: continue
            seen.add(title)
            year = re.search(r"(19|20)\d\d", row[1]["text"]) if group == "originals" else None
            shows.append({"title": title, "link": row[0]["link"], "group": group,
                          "year": year[0] if year else ""})
    return shows

def batches(seq, n=50):
    for i in range(0, len(seq), n): yield seq[i:i + n]

def add_imdb_ids(films):
    """Wikipedia link -> Wikidata item -> IMDb ID (no title guessing)."""
    qids = {}
    for chunk in batches(sorted({f["link"] for f in films if f["link"]})):
        q = get(WIKI, action="query", prop="pageprops", ppprop="wikibase_item",
                redirects=1, titles="|".join(chunk))["query"]
        norm = {x["from"]: x["to"] for x in q.get("normalized", [])}
        redir = {x["from"]: x["to"] for x in q.get("redirects", [])}
        found = {p["title"]: p.get("pageprops", {}).get("wikibase_item") for p in q["pages"].values()}
        for title in chunk:
            n = norm.get(title, title)
            qids[title] = found.get(redir.get(n, n))
    info = {}
    for chunk in batches(sorted({v for v in qids.values() if v})):
        for qid, ent in get(DATA, action="wbgetentities", props="claims", ids="|".join(chunk))["entities"].items():
            def values(prop):
                return [c["mainsnak"]["datavalue"]["value"] for c in ent.get("claims", {}).get(prop, [])
                        if "datavalue" in c["mainsnak"]]
            tt = next((v for v in values("P345") if v.startswith("tt")), None)
            series = any(v["id"] in ("Q5398426", "Q1259759") for v in values("P31"))
            info[qid] = (tt, "series" if series else "movie")
    for f in films:
        f["id"], f["type"] = info.get(qids.get(f["link"]), (None, "movie"))

def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s.replace("&", "and"))

def cinemeta_match(f):
    """Fallback: exact series title (and year +/- 1 for originals)."""
    try:
        res = get(f"{CINEMETA}/catalog/series/top/search={urllib.parse.quote(f['title'], safe='')}.json")
    except Exception:
        return None
    for m in res.get("metas", []):
        year = re.match(r"\d{4}", str(m.get("releaseInfo", "")))
        close = not f["year"] or (year and abs(int(year[0]) - int(f["year"])) <= 1)
        if norm(m.get("name", "")) == norm(f["title"]) and close:
            return m.get("imdb_id") or m.get("id")

def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

def logo_url():
    owner, name = REPO.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/logo.png"

def enrich(meta):
    """Add the synopsis, rating, genres etc. from Cinemeta, Stremio's own source."""
    try:
        full = get(f"{CINEMETA}/meta/{meta['type']}/{meta['id']}.json").get("meta") or {}
    except Exception:
        return  # keep the basic details
    note = meta.get("description", "")
    for key in ("description", "runtime", "imdbRating", "genres", "director", "cast", "links",
                "trailers", "trailerStreams", "released", "releaseInfo", "background", "logo"):
        if full.get(key):
            meta[key] = full[key]
    if full.get("description"):
        meta["description"] = full["description"]

def main():
    shows = parse_shows(get(WIKI, action="parse", page=PAGE, prop="text", formatversion=2)["parse"]["text"])
    print(len(shows), "series on the list")
    if len(shows) < 150:
        raise SystemExit("Too few series: the page layout probably changed. Not publishing.")
    add_imdb_ids(shows)
    for f in shows:
        if not f["id"]: f["id"] = cinemeta_match(f)
    groups, used, missed = {"originals": [], "acquired": []}, set(), []
    for f in sorted(shows, key=lambda f: norm(f["title"])):
        if not f["id"]:
            missed.append(f["title"]); continue
        if f["id"] in used: continue
        used.add(f["id"])
        art = "https://images.metahub.space/{}/medium/" + f["id"] + "/img"
        groups[f["group"]].append({"id": f["id"], "type": "series", "name": f["title"],
            "poster": art.format("poster"), "background": art.format("background"), "logo": art.format("logo")})
    print("Fetching details...", flush=True)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(enrich, groups["originals"] + groups["acquired"]))
    out = Path("public"); shutil.rmtree(out, ignore_errors=True)
    names = {"originals": "Adult Swim Originals", "acquired": "Adult Swim Acquired"}
    manifest = {"id": "community.adultswim.catalogue", "version": "1.0.0", "name": "Adult Swim",
        "description": "Every series on Adult Swim, past and present.",
        "resources": ["catalog"], "types": ["series"],
        "catalogs": [{"type": "series", "id": g, "name": n, "extra": [{"name": "skip"}]} for g, n in names.items()]}
    for g, metas in groups.items():
        write(out / f"catalog/series/{g}.json", {"metas": metas[:100]})
        for i, chunk in enumerate(batches(metas, 100)):
            if i: write(out / f"catalog/series/{g}/skip={i * 100}.json", {"metas": chunk})
        print(len(metas), "in", names[g])
    if Path("logo.png").exists():
        shutil.copy("logo.png", out / "logo.png")
        manifest["logo"] = logo_url()
    write(out / "manifest.json", manifest)
    (out / "unmatched.txt").write_text("\n".join(missed), encoding="utf-8")
    print(len(missed), "unmatched")

if __name__ == "__main__":
    main()
