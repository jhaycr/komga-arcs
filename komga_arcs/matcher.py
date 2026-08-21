"""Matching engine: CBL reading-list entries -> Komga books.

Hard-won rules (learned against a real 9,000-book library — do not regress):

* Series are keyed by **folder name**, never Komga's series metadata title.
  Metadata titles come from ComicInfo.xml and use forms like ``Wolverine
  (2020-)`` or drop the year entirely; folder names are the ground truth.
* Issue numbers are parsed from **file names**, falling back to Komga's number
  metadata only when the name has no parseable number. Komga's number field
  can be a positional index (1..N) when ComicInfo data is odd.
* Year forms ``(2020)``, ``(2020-)`` and ``(2020-2023)`` are all understood.
* The CBL volume year is **strict (+/-1)**: an entry with a volume year never
  matches a library series whose year differs by more than one — even when it
  is the only series with that name. X-Terminators (2022) must never satisfy
  an X-Terminators (1988) entry.
* Leading "The " is stripped on both sides; ``&`` equals ``and``.
"""
import re
import xml.etree.ElementTree as ET
from collections import defaultdict

YEAR_RE = re.compile(r"\(\s*(\d{4})\s*[-–]?\s*(?:\d{4})?\s*\)\s*$")


def norm(s):
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s[4:] if s.startswith("the ") else s


def numkey(n):
    n = str(n).strip().replace("½", "0.5")
    try:
        return f"{float(n):g}"
    except ValueError:
        return n.lower()


def name_num(name):
    base = re.sub(r"\s*\((?:19|20)\d{2}\)\s*", " ", name)
    m = (re.search(r"(?:^|\s)#?0*(\d+(?:\.\d+)?)\s*\((?:19|20)\d{2}", name)
         or re.search(r"\b0*(\d+(?:\.\d+)?)\s*$", base.strip())
         or re.search(r"\s0*(\d+(?:\.\d+)?)(?:\s|$)", base))
    return m.group(1) if m else None


def build_index(books):
    """books: iterable of {"id", "series" (folder name), "name", "num"}."""
    idx = defaultdict(list)
    for b in books:
        t = b["series"]
        m = YEAR_RE.search(t)
        year = int(m.group(1)) if m else None
        key = norm(YEAR_RE.sub("", t))
        slot = next((x for x in idx[key] if x[0] == year), None)
        if slot is None:
            slot = (year, {})
            idx[key].append(slot)
        slot[1].setdefault(numkey(name_num(b["name"]) or b["num"]), b["id"])
    return idx


def match_cbl(idx, path):
    """Returns (matched_book_ids, missing_entries, total).

    missing entries are (series, volume, number, comicvine_volume_id) tuples.
    """
    tree = ET.parse(path)
    books = tree.getroot().findall(".//Book")
    matched, missing = [], []
    for bk in books:
        sname, vol, num = bk.get("Series", ""), bk.get("Volume", ""), bk.get("Number", "")
        db = bk.find("Database[@Name='cv']")
        cvid = db.get("Series") if db is not None else None
        cands = idx.get(norm(sname), [])
        try:
            v = int(vol)
        except ValueError:
            v = None
        bid = None
        ordered = sorted(cands, key=lambda x: (
            0 if x[0] == v else 1 if (x[0] and v and abs(x[0] - v) <= 1) else 2))
        for year, nums in ordered:
            # STRICT year rule — see module docstring.
            if v and year and abs(year - v) > 1:
                continue
            bid = nums.get(numkey(num))
            if bid:
                break
        if bid:
            matched.append(bid)
        else:
            missing.append((sname, vol, num, cvid))
    return matched, missing, len(books)
