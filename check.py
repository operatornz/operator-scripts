#!/usr/bin/env python3
"""
check.py  -  checks a client's custom values before they are written to GHL. It never calls GHL.

Claude reads the sub-account through the GHL connector (get-custom-values) and saves the reply to a file.
This script compares the client's values against it and writes changes.json. Claude then writes each change
through the connector (update-custom-value) and runs verify on a fresh read.

  python3 check.py check  --current current.json --data ai.json manual.json offers.json --out changes.json [--report dry-run.txt]
  python3 check.py verify --current after.json --changes changes.json
  python3 check.py values --current current.json --out values.json     (input for build_gbp_csv.py and make_wallet_pass.py)

Exit codes: 0 fine, 1 verify mismatch, 2 blocked (no changes.json written).
"""

import argparse
import json
import re
import sys
from datetime import datetime

DEFAULT_REQUIRED = ["seo_business_name", "owner_name", "display_phone", "service_1", "area_1"]
FIELDKEY_RE = re.compile(r"custom_values\.([A-Za-z0-9_]+)")
SLOT_URL_RE = re.compile(r"^(service|area)_\d+_url$")
CARD_SLOTS = range(1, 7)  # service cards on the home page
CARD_NAME_MAX = 30        # same number as Copy Rules
CARD_KEY_RE = re.compile(r"^service_(\d+)(_description)?$")
# keys the AI writes (Copy Rules, Hero to Contact). Offers, Fixed text, IDs, URLs and images are not copy.
COPY_KEY_RE = re.compile(
    r"^(hero_(eyebrow|headline|bullet_[12])|services_(headline|subheadline)|home_trust_(heading|paragraph)"
    r"|stat_[123]_(headline|subheadline)|service_\d+(_description)?|s\d+_(price_range|cost_[13]|why_[123])"
    r"|areas_(intro|heading)|area_\d+_intro|why_choose_bullet_subheadline_[123]|about_paragraph_[12]"
    r"|project_[1-4]_description|review_[1-6]_(quote|nameservice)|faq_[qa][1-9]|contact_subheadline)$")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿️]")


def read_values(path):
    """{key: {"id", "name", "value"}} from a saved connector read. Keyed on the real fieldKey, never the display name."""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if isinstance(d, list) and d and isinstance(d[0], dict) and "text" in d[0]:  # connector reply saved as-is
        d = json.loads(d[0]["text"])
    if isinstance(d, dict) and "data" in d:
        d = d["data"]
    if isinstance(d, dict) and "customValues" in d:
        d = d["customValues"]
    if not isinstance(d, list):
        sys.exit(f"{path}: not a custom values read.")
    out, dupes = {}, []
    for cv in d:
        m = FIELDKEY_RE.search(cv.get("fieldKey", ""))
        if not m:
            continue
        key = m.group(1)
        if key in out:
            dupes.append(key)
            continue
        # a blank value comes back with no value field. GHL's PUT needs a non-empty name.
        out[key] = {"id": cv["id"], "name": cv.get("name") or key, "value": cv.get("value") or ""}
    return out, dupes


def load_data(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    # AI replies come wrapped in ```json fences. Take the outermost { ... }.
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        sys.exit(f"{path} has no JSON object in it.")
    try:
        raw = json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        line = text[start:end + 1].splitlines()[e.lineno - 1] if e.lineno else ""
        sys.exit(f"{path} is not valid JSON: {e.msg} at line {e.lineno}.\n  > {line.strip()[:120]}")
    if "values" in raw and isinstance(raw["values"], dict):
        values, cfg = raw["values"], {k: v for k, v in raw.items() if k.startswith("_")}
    else:
        values = {k: v for k, v in raw.items() if not k.startswith("_")}
        cfg = {k: v for k, v in raw.items() if k.startswith("_")}
    return {k: ("" if v is None else str(v)) for k, v in values.items()}, cfg


def slot_info(key):
    """(kind, n, rest) for slot-style keys, else None. s3_cost_1 belongs to service 3. rest is "" for the slot itself."""
    m = re.match(r"^(service|area)_(\d+)(?:_(.+))?$", key)
    if m:
        return m.group(1), int(m.group(2)), m.group(3) or ""
    m = re.match(r"^s(\d+)_(.+)$", key)
    if m:
        return "service", int(m.group(1)), "s_" + m.group(2)
    return None


def derive_values(data_values, current):
    """Auto-filled keys (Copy Rules rule 12), each computed from one source value so they never disagree.
    A derived value always replaces what the AI or a human typed. Returns the keys that differ from the sub-account."""
    def src(k):
        v = data_values.get(k)
        if v is None:
            v = current.get(k, {}).get("value", "")
        return str(v).strip()

    want = {}
    n = re.sub(r"[^\d]", "", src("review_total"))
    if n:
        want["review_count"] = f"{n}+ reviews"
        want["stat_3_headline"] = f"{n}+"
    digits = re.sub(r"[^\d]", "", src("display_phone"))
    if digits.startswith("0") and len(digits) >= 8:
        want["seo_phone_number"] = "+64" + digits[1:]
    elif digits.startswith("64") and len(digits) >= 10:
        want["seo_phone_number"] = "+" + digits
    if src("google_maps_url"):
        want["gbp_share_link"] = src("google_maps_url")

    derived, replaced = {}, []
    for k, v in want.items():
        if k not in current:
            continue
        old = data_values.get(k)
        if old is not None and old.strip() and old.strip() != v:
            replaced.append(f"{k}: you had '{old[:40]}', derived '{v[:40]}'")
        data_values[k] = v
        if current[k]["value"] != v:
            derived[k] = v
    return derived, replaced


def run_checks(final, current_vals, data_values, cfg, verbose=False):
    blocking, warnings = [], []
    current_keys = set(current_vals)

    unknown = sorted(k for k in data_values if k not in current_keys)
    if unknown:
        blocking.append(("UNKNOWN KEY (not in this sub-account, typo or wrong snapshot)", unknown))

    required = list(dict.fromkeys(DEFAULT_REQUIRED + cfg.get("_required", [])))
    missing = [k for k in required if not str(final.get(k, "")).strip()]
    if missing:
        blocking.append(("REQUIRED BUT EMPTY", missing))

    banned = [b for b in cfg.get("_banned", []) if b.strip()]
    hits = [f"{k} contains '{b[:40]}'" for k, v in final.items() for b in banned if b.lower() in v.lower()]
    if hits:
        blocking.append(("BANNED TEXT", hits))

    # Copy Rules rule 4 on written copy: no em or en dashes, no double quotes, no emoji, no line breaks
    char_issues = []
    for k, v in sorted(data_values.items()):
        if not COPY_KEY_RE.match(k):
            continue
        for bad, label in ((re.compile(r"[–—]"), "dash"), (re.compile(r"[\"“”]"), "double quote"),
                           (EMOJI_RE, "emoji"), (re.compile(r"[\r\n]|<br", re.I), "line break")):
            if bad.search(v):
                char_issues.append(f"{k} has a {label}")
    if char_issues:
        blocking.append(("BANNED CHARACTER (Copy Rules rule 4)", char_issues))

    # no sentence of 7 or more words in two values. The shared price sentence in areas 10 to 40 is allowed.
    seen = {}
    for k, v in sorted(data_values.items()):
        if not COPY_KEY_RE.match(k):
            continue
        for s in re.split(r"(?<=[.!?])\s+", v):
            norm = re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()
            if len(norm.split()) >= 7 and not norm.startswith("the first hour is"):
                seen.setdefault(norm, []).append(k)
    repeats = [f"{', '.join(keys)}: '{n[:60]}...'" for n, keys in seen.items() if len(set(keys)) > 1]
    if repeats:
        blocking.append(("SAME SENTENCE IN TWO VALUES (7+ words)", sorted(repeats)))

    # every filled slot has a URL, every URL has a slot, no orphan fields on empty slots
    slot_issues = []
    for k, v in final.items():
        info = slot_info(k)
        if not info or not v.strip():
            continue
        kind, n, rest = info
        parent = f"{kind}_{n}"
        if rest == "":
            url_key = f"{parent}_url"
            if url_key in final and not final[url_key].strip():
                slot_issues.append(f"{k} is filled but {url_key} is empty")
        elif parent in final and not final[parent].strip():
            slot_issues.append(f"{k} is filled but {parent} is empty (orphan, shows up as a broken link or nav row)")
    if slot_issues:
        blocking.append(("SLOT MISMATCH", sorted(slot_issues)))

    url_issues = [f"{k} = '{v}'" for k, v in final.items()
                  if SLOT_URL_RE.match(k) and v.strip() and not v.strip().startswith("/")]
    if url_issues:
        warnings.append(("PAGE URL NOT A PATH (expected to start with /)", sorted(url_issues)))

    groups = {}
    for k, v in final.items():
        info = slot_info(k)
        if v.strip() and info:
            groups.setdefault((info[0], info[2]), {}).setdefault(v.strip(), []).append(k)
    dupes = [f"{', '.join(sorted(keys))} all = '{v[:60]}'"
             for _, vals in sorted(groups.items()) for v, keys in vals.items() if len(keys) > 1]
    url_d = [d for d in dupes if re.search(r"_url\b", d.split(" all =")[0])]
    if url_d:
        blocking.append(("DUPLICATE PAGE URL (two slots point at the same page)", url_d))
    if [d for d in dupes if d not in url_d]:
        warnings.append(("DUPLICATE COPY ACROSS SLOTS (cloned SEO or text)", [d for d in dupes if d not in url_d]))

    # only the values being written, so a one-image patch is never blocked by an old description elsewhere
    card_issues = []
    for k, v in sorted(data_values.items()):
        m = CARD_KEY_RE.match(k)
        if m and int(m.group(1)) in CARD_SLOTS and not m.group(2) and len(v.strip()) > CARD_NAME_MAX:
            card_issues.append(f"{k} is {len(v.strip())} characters, max {CARD_NAME_MAX} (card headline line 1)")
    if card_issues:
        blocking.append(("SERVICE CARD HEADLINE (cards 1 to 6 must line up)", card_issues))

    emptied = sorted(k for k, v in data_values.items()
                     if k in current_vals and not v.strip() and current_vals[k].strip() and not slot_info(k))
    if emptied:
        warnings.append(("WILL BE EMPTIED (check that part of the page doesn't show blank)", emptied))

    for key, title in (("_open", "OPEN QUESTIONS FROM THE AI"),
                       ("_open_client", "OPEN FOR THE CLIENT (goes in the Preview email)"),
                       ("_open_internal", "OPEN FOR US (Client Record only)")):
        open_q = [str(q) for q in cfg.get(key, []) if str(q).strip()]
        if open_q:
            warnings.append((title, open_q))

    not_set = sorted(k for k in current_keys if k not in data_values)
    if not_set:
        shown = not_set if (verbose or len(not_set) <= 20) else \
            [f"{len(not_set)} keys, e.g. " + ", ".join(not_set[:6]) + " (use --verbose to list all)"]
        warnings.append(("NOT IN CLIENT JSON (keeps the value it has now)", shown))
    return blocking, warnings


def section(title, items):
    return [f"\n{title} ({len(items)})"] + [f"  - {i}" for i in items]


def cmd_check(args):
    data_values, cfg = {}, {}
    for path in args.data:
        v, c = load_data(path)
        data_values.update(v)  # later files win
        for ck, cv in c.items():
            cfg[ck] = (cfg.get(ck, []) + cv) if isinstance(cv, list) else cv

    current, dupes = read_values(args.current)
    derived, replaced = derive_values(data_values, current)
    final = {k: v["value"] for k, v in current.items()}
    final.update({k: v for k, v in data_values.items() if k in final})
    changes = [k for k, v in data_values.items() if k in current and current[k]["value"] != v]
    blocking, warnings = run_checks(final, {k: v["value"] for k, v in current.items()}, data_values, cfg, args.verbose)

    lines = [f"CHECK  |  {datetime.now().strftime('%Y-%m-%d %H:%M')}",
             f"Custom values in sub-account: {len(current)}  |  in client JSON: {len(data_values)}  |  to change: {len(changes)}"]
    if dupes:
        lines += section("DUPLICATE KEYS IN SUB-ACCOUNT", sorted(set(dupes)))
    if derived:
        lines += section("DERIVED BY THE SCRIPT (nobody types these)", [f"{k} = {v}" for k, v in sorted(derived.items())])
    if replaced:
        warnings.append(("DERIVED VALUE REPLACED YOURS", replaced))
    for title, items in blocking:
        lines += section("BLOCK: " + title, items)
    for title, items in warnings:
        lines += section("WARN: " + title, items)
    paths = sorted((k, final[k]) for k in final if SLOT_URL_RE.match(k) and final[k].strip())
    if paths:
        lines += section("PAGE PATHS TO SET BY HAND (Pages and Paths step)", [f"{k}: {v}" for k, v in paths])

    if blocking:
        lines.append("\nBLOCKED. Fix every BLOCK item. Nothing written.")
    else:
        out = [{"key": k, "id": current[k]["id"], "name": current[k]["name"], "value": data_values[k]} for k in changes]
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1, ensure_ascii=False)
        lines.append(f"\nOK. {len(out)} changes in {args.out}. Write each one with update-custom-value, then run verify.")
    text = "\n".join(lines)
    print(text)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    return 2 if blocking else 0


def cmd_verify(args):
    after, _ = read_values(args.current)
    with open(args.changes, encoding="utf-8") as f:
        changes = json.load(f)
    bad = [f"{c['key']}: wanted '{c['value'][:50]}' got '{after.get(c['key'], {}).get('value', '')[:50]}'"
           for c in changes if after.get(c["key"], {}).get("value", "") != c["value"]]
    print(f"Checked {len(changes)} values. " + ("All match." if not bad else f"{len(bad)} DO NOT MATCH"))
    for b in bad:
        print("  - " + b)
    return 1 if bad else 0


def cmd_values(args):
    cur, _ = read_values(args.current)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"values": {k: v["value"] for k, v in sorted(cur.items())}}, f, indent=1, ensure_ascii=False)
    print(f"{len(cur)} values to {args.out}")
    return 0


def main():
    p = argparse.ArgumentParser(description="Check client custom values before a GHL write.")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--current", required=True, help="saved get-custom-values read of the target sub-account")
    c.add_argument("--data", required=True, nargs="+", help="client JSON files (AI reply, manual, offers). Later files win.")
    c.add_argument("--out", required=True, help="changes.json, written only when nothing blocks")
    c.add_argument("--report")
    c.add_argument("--verbose", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--current", required=True, help="fresh read after the writes")
    v.add_argument("--changes", required=True)
    x = sub.add_parser("values")
    x.add_argument("--current", required=True)
    x.add_argument("--out", required=True)
    args = p.parse_args()
    return {"check": cmd_check, "verify": cmd_verify, "values": cmd_values}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
