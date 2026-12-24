#!/usr/bin/env python
"""
Auto-sync publications from Google Scholar into _bibliography/papers.bib.

For each paper on the author's Google Scholar profile, this script checks
whether it already exists in papers.bib (matched by title). If not, it
appends a minimal BibTeX stub so the publication page stays up to date.

The BibTeX stub is intentionally minimal — fill in the journal/venue,
DOI, abstract, etc. manually after the script adds it.

Google Scholar is fetched with one plain HTTP request for the profile's
publication list (no `scholarly`): scholarly reacts to a captcha by opening a
browser and waiting up to a week for a human, and to a 403 by sleeping 1-2
minutes per retry, which made every CI run hit the job timeout. Full metadata
(author list, venue, DOI) comes from OpenAlex. If Scholar blocks the runner,
the script emits a warning and exits 0 so the next monthly run retries.

Run manually:  python bin/update_scholar_publications.py
Runs via:       .github/workflows/update-publications.yml (monthly)
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml


BIB_FILE = "_bibliography/papers.bib"


def load_scholar_user_id() -> str:
    config_file = "_data/socials.yml"
    if not os.path.exists(config_file):
        print(f"Config file {config_file} not found.")
        sys.exit(1)
    try:
        with open(config_file) as f:
            config = yaml.safe_load(f)
        scholar_id = config.get("scholar_userid")
        if not scholar_id:
            print("No 'scholar_userid' in _data/socials.yml.")
            sys.exit(1)
        return scholar_id
    except yaml.YAMLError as e:
        print(f"YAML parse error in {config_file}: {e}")
        sys.exit(1)


def extract_existing_titles(bib_content: str) -> set:
    """Return a set of lowercased titles already in papers.bib."""
    titles = set()
    for m in re.finditer(r"title\s*=\s*[\{\"](.*?)[\}\"]", bib_content, re.IGNORECASE | re.DOTALL):
        titles.add(re.sub(r"\s+", " ", m.group(1)).lower().strip())
    return titles


def make_bibtex_key(authors: str, year: str, existing_keys: set) -> str:
    """Generate a unique BibTeX key like XuEtAl2024."""
    first = authors.split(" and ")[0].strip()
    # Handle both "Last, First" and "First Last"
    last_name = first.split(",")[0] if "," in first else first.split()[-1]
    last_name = re.sub(r"[^A-Za-z]", "", last_name).lower()
    base = f"{last_name}{year}"
    key = base
    suffix = 97  # 'a'
    while key in existing_keys:
        key = f"{base}{chr(suffix)}"
        suffix += 1
    existing_keys.add(key)
    return key


def extract_existing_keys(bib_content: str) -> set:
    return set(re.findall(r"@\w+\{(\w+),", bib_content))


def incompleteness_reasons(bib: dict) -> list[str]:
    """Return why a Scholar publication's metadata isn't usable, or [] if it's fine.

    Scholar's author-level fetch often returns a shallow record for a given
    publication (no author string, no year) unless that entry is deep-filled
    individually. Rather than writing "Unknown Author" / "????" straight into
    papers.bib, we skip those and retry on the next scheduled run.
    """
    reasons = []
    if not bib.get("title", "").strip():
        reasons.append("missing title")
    author = bib.get("author", "").strip()
    if not author or author.lower() == "unknown author":
        reasons.append("missing author")
    year = str(bib.get("pub_year", "")).strip()
    if not year.isdigit():
        reasons.append("missing/invalid year")
    return reasons


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def openalex_lookup(title: str) -> dict:
    """Fetch metadata for `title` from OpenAlex; return a bib dict or {}.

    Google Scholar serves a bot-verification page for per-publication pages, so
    scholarly.fill(pub) can't get author lists. OpenAlex is free and keyless.
    Only an exact (normalized) title match is accepted.
    """
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(
        {"search": title, "per_page": 5}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "personal-website-publication-sync"})
    with urllib.request.urlopen(req, timeout=20) as r:
        results = json.load(r).get("results", [])
    for w in results:
        if _norm(w.get("display_name") or "") != _norm(title):
            continue
        authors = [a["author"]["display_name"] for a in w.get("authorships", [])]
        if not authors:
            continue
        source = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
        bib = {
            "title": title,
            "author": " and ".join(authors),
            "pub_year": str(w.get("publication_year") or ""),
            "venue": source,
        }
        if w.get("type") == "article" and source:
            bib["journal"] = source
        if w.get("doi"):
            bib["doi"] = w["doi"].replace("https://doi.org/", "")
        return bib
    return {}

SCHOLAR_URL = "https://scholar.google.com/citations"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
CAPTCHA_MARKERS = ("gs_captcha", "recaptcha", "captcha-form", "unusual traffic")


class ScholarBlocked(Exception):
    """Google Scholar refused the request (captcha / 403 / 429)."""


def _strip_tags(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def fetch_scholar_publications(scholar_id: str, page_size: int = 100, max_pages: int = 5) -> list[dict]:
    """Return [{title, author, venue, pub_year}] from the public profile list.

    The profile list truncates long author lists with "...", so `author` here
    is only a fallback; OpenAlex supplies the full list.
    """
    pubs = []
    for page in range(max_pages):
        query = urllib.parse.urlencode(
            {"user": scholar_id, "hl": "en", "cstart": page * page_size, "pagesize": page_size}
        )
        req = urllib.request.Request(
            f"{SCHOLAR_URL}?{query}",
            headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                raise ScholarBlocked(f"HTTP {e.code}") from e
            raise
        if any(m in body.lower() for m in CAPTCHA_MARKERS) or "sorry/index" in body:
            raise ScholarBlocked("captcha / bot-verification page")

        rows = re.findall(r'<tr class="gsc_a_tr">(.*?)</tr>', body, re.DOTALL)
        if not rows and page == 0:
            if 'id="gsc_prf_in"' not in body:
                raise ScholarBlocked("profile page not served (no profile header)")
            raise RuntimeError("Scholar profile parsed but no publication rows found; page layout may have changed")
        for row in rows:
            title_m = re.search(r'class="gsc_a_at"[^>]*>(.*?)</a>', row, re.DOTALL)
            grays = re.findall(r'<div class="gs_gray">(.*?)</div>', row, re.DOTALL)
            year_m = re.search(r'<span class="gsc_a_h[^"]*">(\d{4})</span>', row)
            venue = re.sub(r'<span class="gs_oph">.*?</span>', "", grays[1]) if len(grays) > 1 else ""
            pubs.append({
                "title": _strip_tags(title_m.group(1)) if title_m else "",
                "author": _strip_tags(grays[0]) if grays else "",
                "venue": _strip_tags(venue),
                "pub_year": year_m.group(1) if year_m else "",
            })
        if len(rows) < page_size:
            break
        time.sleep(2)
    return pubs


def pub_to_bibtex_stub(pub: dict, existing_keys: set) -> tuple[str, str]:
    """Convert a {"bib": {...}} publication dict to a minimal BibTeX entry."""
    bib = pub.get("bib", {})
    title = bib.get("title", "").replace("{", "").replace("}", "")
    authors = bib.get("author", "")
    year = str(bib.get("pub_year", ""))
    venue = bib.get("venue", "")
    abstract = bib.get("abstract", "")

    key = make_bibtex_key(authors, year, existing_keys)

    # Guess entry type
    if any(x in venue.lower() for x in ["arxiv", "preprint", "biorxiv"]):
        entry_type = "misc"
    elif bib.get("journal"):
        entry_type = "article"
    else:
        entry_type = "inproceedings"

    lines = [f"@{entry_type}{{{key},"]
    lines.append(f"  bibtex_show = {{true}},")
    lines.append(f"  title = {{{title}}},")
    lines.append(f"  author = {{{authors}}},")
    lines.append(f"  year = {{{year}}},")

    if entry_type == "misc":
        lines.insert(1, "  abbr = {Preprint},")
        m = re.search(r"arxiv\.(\d{4}\.\d{4,5})", bib.get("doi", ""), re.IGNORECASE)
        if m:
            lines.append(f"  html = {{https://arxiv.org/abs/{m.group(1)}}},")
        server = "Preprint"
        hay = f"{venue} {bib.get('doi', '')}".lower()
        for name in ("arXiv", "bioRxiv", "medRxiv", "PsyArXiv", "SSRN", "Research Square"):
            if name.lower() in hay:
                server = name
                break
        lines.append(f"  note = {{{server}}},")
    elif bib.get("journal"):
        lines.append(f"  journal = {{{bib['journal']}}},")
    elif venue:
        lines.append(f"  booktitle = {{{venue}}},")

    if bib.get("doi"):
        lines.append(f"  doi = {{{bib['doi']}}},")

    if abstract:
        short_abstract = abstract[:500] + ("..." if len(abstract) > 500 else "")
        lines.append(f"  abstract = {{{short_abstract}}},")

    lines.append("}")
    return key, "\n".join(lines)


def main() -> None:
    scholar_id = load_scholar_user_id()
    print(f"Fetching publications for Google Scholar ID: {scholar_id}")

    # Read existing papers.bib
    if os.path.exists(BIB_FILE):
        with open(BIB_FILE) as f:
            bib_content = f.read()
    else:
        bib_content = "---\n---\n\n"

    existing_titles = extract_existing_titles(bib_content)
    existing_keys = extract_existing_keys(bib_content)

    try:
        publications = fetch_scholar_publications(scholar_id)
    except ScholarBlocked as e:
        msg = f"Google Scholar blocked the request ({e}); no changes made, will retry next run."
        print(f"::warning::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as f:
                f.write(f"**{msg}**\n")
        return
    print(f"Found {len(publications)} publications on Google Scholar.")

    new_entries = []
    skipped = []
    for scholar_bib in publications:
        raw_title = scholar_bib["title"]
        norm_title = re.sub(r"\s+", " ", raw_title).lower().strip()
        if norm_title and norm_title in existing_titles:
            print(f"  [exists] {raw_title}")
            continue

        # Scholar's list view gives initials-only, often truncated ("...")
        # author lists and no DOI, so the full record must come from OpenAlex.
        bib = {**scholar_bib, "author": ""}
        try:
            oa = openalex_lookup(raw_title) if raw_title else {}
            if oa:
                print(f"  [openalex] {raw_title}")
                bib = {**bib, **oa, "venue": oa.get("venue") or scholar_bib["venue"]}
        except Exception as e:
            print(f"  [openalex-failed] {raw_title} -- {e}")
        reasons = incompleteness_reasons(bib)
        if reasons:
            label = raw_title or "(untitled)"
            print(f"  [skipped-incomplete] {label} -- {', '.join(reasons)}")
            skipped.append(f"{label} -- {', '.join(reasons)}")
            continue

        print(f"  [new]    {raw_title}")
        _, entry = pub_to_bibtex_stub({"bib": bib}, existing_keys)
        new_entries.append(entry)
        existing_titles.add(norm_title)

    if skipped:
        print(f"\n{len(skipped)} publication(s) skipped due to incomplete Scholar metadata "
              f"(will retry next run; add manually if this persists):")
        for line in skipped:
            print(f"  - {line}")

    if not new_entries:
        print("No new publications to add.")
        return

    with open(BIB_FILE, "w") as f:
        f.write(bib_content.rstrip() + "\n\n")
        for entry in new_entries:
            f.write(entry + "\n\n")

    print(f"Added {len(new_entries)} new publication(s) to {BIB_FILE}.")
    print("Remember to fill in DOIs, abstracts, and other fields manually.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Unexpected error: {e}")
        sys.exit(1)
