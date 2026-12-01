#!/usr/bin/env python3
"""
build_gbp_csv.py  -  turn Claude's GBP post text into a GHL Social Planner CSV: order, images, area line, dates, checks.

No AI in here. It writes only the CSV. It never touches GHL and never needs a token.

  python3 build_gbp_csv.py --values values.json --posts gbp-posts.json \
      --out gbp-posts.csv [--start "2026-11-24 09:12"] [--exclude service_3_image_2 ...]

--values   a custom values export (check.py values). {"values": {...}} or a flat {key: value} file.
--posts    [{"service": 1 to 8, "type": "promo" or "tip", "angle": "...", "text": "..."}, ...]  (52 by default)
           The text has no dates, no image and no "Serving ..." line. The script adds those.
--start    first post time, NZ time. Default: 8 minutes from now.
--exclude  image keys the photo audit flagged. The script uses the service's other image, or stops.

What it does
  Order    services go round in the same order, so a service never repeats inside 8 posts. Services with more posts go first.
  Image    service_N_image on a service's 1st, 3rd, 5th post. service_N_image_2 on its 2nd, 4th, 6th.
  Areas    adds "Serving A, B and C." Three areas a post, rotating area_1 to area_8 so each gets about the same.
  Dates    first post at --start. Then every 7 days on the same weekday, 08:00 to 18:00 NZ, at least 45 minutes
           away from the previous post's time of day. Same inputs give the same dates.
  Checks   any BLOCK means no CSV is written.
"""

import argparse
import csv
import json
import random
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NZ = ZoneInfo("Pacific/Auckland")
SERVICES = range(1, 9)
AREA_KEYS = [f"area_{n}" for n in range(1, 9)]
AREAS_PER_POST = 3
MAX_CHARS, MIN_CHARS = 1500, 150
DAY_START, DAY_END, MIN_TIME_GAP = 8 * 60, 18 * 60, 45  # minutes
HEADER = ["postAtSpecificTime (YYYY-MM-DD HH:mm:ss)", "content", "link (OGmetaUrl)", "imageUrls", "gifUrl", "videoUrls",
          "thumbnailUrl"]

BANNED = ["delve", "tapestry", "landscape", "robust", "multifaceted", "pivotal", "crucial", "indelible", "testament",
          "nuances", "realm", "cheapest", "best", "limited time", "act now", "hurry", "don't miss", "last chance",
          "only today", "while stocks last"]
ALLCAPS_OK = {"RCBO", "RCBOS", "EVNEX", "HVAC", "WIFI"}
PHONE_RE = re.compile(r"(?:\+?\d[\d \-()]{6,}\d)")
LINK_RE = re.compile(r"(https?://|www\.|\b[a-z0-9\-]+\.(?:co\.nz|com|nz|net|org)\b)", re.I)


def load_values(path):
    d = json.load(open(path, encoding="utf-8"))
    return d.get("values", d) if isinstance(d, dict) else {}


def load_posts(path):
    d = json.load(open(path, encoding="utf-8"))
    return d.get("posts", d) if isinstance(d, dict) else d


def first_line(text):
    return re.split(r"(?<=[.?!])\s|\n", text.strip(), maxsplit=1)[0].strip().lower()


def check_post(i, p, blocks, warns):
    t = p.get("text", "")
    tag = f"post {i + 1} (service {p.get('service')})"
    if p.get("service") not in SERVICES:
        blocks.append(f"{tag}: service must be 1 to 8")
    if p.get("type") not in ("promo", "tip"):
        blocks.append(f"{tag}: type must be promo or tip")
    if not p.get("angle"):
        warns.append(f"{tag}: no angle recorded")
    if not t.strip():
        blocks.append(f"{tag}: empty text")
        return
    if "—" in t or "–" in t:
        blocks.append(f"{tag}: has a dash character (em or en dash). Use a full stop or a comma")
    if "{{" in t or "}}" in t or "[" in t:
        blocks.append(f"{tag}: has a placeholder or bracket")
    low = t.lower()
    for w in BANNED:
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            blocks.append(f"{tag}: banned word or phrase '{w}'")
    if PHONE_RE.search(t):
        blocks.append(f"{tag}: looks like a phone number")
    if LINK_RE.search(t):
        blocks.append(f"{tag}: has a link or web address")
    for w in re.findall(r"\b[A-Z]{4,}\b", t):
        if w not in ALLCAPS_OK:
            blocks.append(f"{tag}: all-capitals word '{w}'")
    if any(l.strip().lower().startswith("serving") for l in t.splitlines()):
        blocks.append(f"{tag}: has a 'Serving ...' line. The script adds it")
    if len(t) < MIN_CHARS:
        warns.append(f"{tag}: only {len(t)} characters")


def image_for(values, service, use, excluded):
    k1, k2 = f"service_{service}_image", f"service_{service}_image_2"
    order = [k1, k2] if use % 2 == 0 else [k2, k1]
    for k in order:
        if values.get(k) and k not in excluded:
            return values[k]
    return None


def schedule(first, n, rng):
    """First post at `first`. Then weekly on the same weekday, 08:00 to 18:00, 45+ minutes from the last time of day."""
    out, prev = [first], first.hour * 60 + first.minute
    for i in range(1, n):
        for _ in range(200):
            m = rng.randint(DAY_START, DAY_END)
            if abs(m - prev) >= MIN_TIME_GAP and m % 60 != 0:
                break
        else:
            m = DAY_START + 7
        d = (first + timedelta(days=7 * i)).replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
        out.append(d)
        prev = m
    return out


def main():
    ap = argparse.ArgumentParser(description="Build the GBP posts CSV.")
    ap.add_argument("--values", required=True)
    ap.add_argument("--posts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--count", type=int, default=52)
    ap.add_argument("--start")
    ap.add_argument("--exclude", nargs="*", default=[])
    a = ap.parse_args()

    values, posts = load_values(a.values), load_posts(a.posts)
    blocks, warns = [], []

    for n in SERVICES:
        if not values.get(f"service_{n}"):
            blocks.append(f"service_{n} is empty in the values file")
        if not (values.get(f"service_{n}_image") or values.get(f"service_{n}_image_2")):
            blocks.append(f"service_{n} has no image")
        elif values.get(f"service_{n}_image") == values.get(f"service_{n}_image_2"):
            warns.append(f"service_{n}: both images are the same file, so its posts all show one photo")
    areas = [values[k] for k in AREA_KEYS if values.get(k)]
    if len(areas) < AREAS_PER_POST:
        blocks.append(f"need at least {AREAS_PER_POST} areas filled in area_1 to area_8, found {len(areas)}")
    if len(posts) != a.count:
        blocks.append(f"expected {a.count} posts, got {len(posts)}")

    for i, p in enumerate(posts):
        check_post(i, p, blocks, warns)

    by_service = defaultdict(list)
    for p in posts:
        if p.get("service") in SERVICES:
            by_service[p["service"]].append(p)
    counts = {n: len(by_service[n]) for n in SERVICES}
    if max(counts.values()) - min(counts.values()) > 1:
        blocks.append(f"posts per service are uneven: {counts}. Each service needs the same number, give or take one")
    firsts = defaultdict(list)
    for p in posts:
        firsts[first_line(p.get("text", ""))].append(p)
    for fl, ps in firsts.items():
        if len(ps) > 1 and fl:
            blocks.append(f"{len(ps)} posts open with the same line: '{fl[:60]}'")
    promos = sum(1 for p in posts if p.get("type") == "promo")
    if posts and not 0.65 <= promos / len(posts) <= 0.85:
        warns.append(f"{promos} promo of {len(posts)} posts. The plan is about 75% promo")

    # order: services with more posts first, then by number. Same order every round, so a service repeats 8 posts later.
    svc_order = sorted(SERVICES, key=lambda n: (-counts[n], n))
    ordered = []
    for r in range(max(counts.values()) if counts else 0):
        for n in svc_order:
            if r < counts[n]:
                ordered.append((n, r, by_service[n][r]))

    uses = defaultdict(int)
    rows, tips_run = [], 0
    ptr = 0
    for pos, (n, r, p) in enumerate(ordered):
        img = image_for(values, n, uses[n], set(a.exclude))
        uses[n] += 1
        if not img and f"service {n}: both images excluded or empty" not in blocks:
            blocks.append(f"service {n}: both images excluded or empty")
        chosen = [areas[(ptr + j) % len(areas)] for j in range(AREAS_PER_POST)]
        ptr = (ptr + AREAS_PER_POST) % len(areas)
        line = "Serving " + ", ".join(chosen[:-1]) + " and " + chosen[-1] + "."
        text = p["text"].strip() + "\n\n" + line
        if len(text) > MAX_CHARS:
            blocks.append(f"post {pos + 1} (service {n}): {len(text)} characters with the area line, max {MAX_CHARS}")
        tips_run = tips_run + 1 if p.get("type") == "tip" else 0
        if tips_run == 3:
            warns.append(f"three tips in a row ending at post {pos + 1}")
        rows.append((text, img, n, p))

    if a.start:
        first = datetime.strptime(a.start, "%Y-%m-%d %H:%M").replace(tzinfo=NZ)
    else:
        first = (datetime.now(NZ) + timedelta(minutes=8)).replace(second=0, microsecond=0)
    rng = random.Random(f"{values.get('seo_business_name', '')}|{first:%Y-%m-%d}")
    when = schedule(first, len(rows), rng)

    print(f"GBP POSTS  |  {values.get('seo_business_name', '?')}  |  {len(rows)} posts  |  {promos} promo, {len(posts) - promos} tip")
    print("  per service: " + ", ".join(f"{n}={counts[n]}" for n in SERVICES))
    if rows:
        print(f"  first {when[0]:%a %Y-%m-%d %H:%M}  last {when[-1]:%a %Y-%m-%d %H:%M}  (NZ time)")
        seen = defaultdict(list)
        for i, (_, _, n, _) in enumerate(rows):
            seen[n].append(i)
        gap = min((b - c for v in seen.values() for c, b in zip(v, v[1:])), default=0)
        print(f"  closest repeat of a service: {gap} posts apart")
    for w in warns:
        print("WARN:", w)
    for b in blocks:
        print("BLOCK:", b)
    if blocks:
        print(f"\n{len(blocks)} BLOCK. No CSV written.")
        return 1

    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        w.writerow(HEADER)
        for d, (text, img, _, _) in zip(when, rows):
            w.writerow([d.strftime("%Y-%m-%d %H:%M"), text, "", img, "", "", ""])
    print(f"\nWrote {len(rows)} posts to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
