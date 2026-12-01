#!/usr/bin/env python3
"""
build_offers.py  -  writes the special-offer email values for one client:
subject_1 to subject_4, offer_1 to offer_4 and reply_cta.

No AI in here. It reads what the client answered, picks the offers, fills the blanks and checks itself.
The wording and suggested prices live in the Offer Bank in Copy Rules (Notion). Claude saves that section, verbatim,
to bank.md on each run. Never reword it here, and never keep a second copy.

bank.md format, per offer: a bold header "Name ~ Suggested price: X", then "Subject:" and "Offer:" lines, then one
"Reply/CTA line" header after the last offer. Suggested price is one of: none, $180, first hour, 25% off first hour.

Input   offers_input.json  (Claude writes it from the corrected Client Record)
  {"first_hour": 179,
   "answers_phone": "Dan",
   "offers": {"small_jobs": "yes", "safety_check": "yes", "power_points": "$200", "heat_pump": "no",
              "cctv": "", "wifi": "yes", "bathroom_fan": "no"}}
  Each answer is yes, no, or the client's own price. A blank is treated as no and flagged.
  Offer ids: small_jobs, safety_check, power_points, heat_pump, cctv, wifi, bathroom_fan.

Output  offers.json  (same shape as ai.json. Pass it to check.py as one more --data file.)

Run
  python3 build_offers.py --bank bank.md --input offers_input.json --out offers.json

Exit codes: 0 written (check the READY line), 2 blocked (nothing written).
"""

import argparse
import json
import math
import os
import re
import sys

SLOTS = 4
MAX_FRACTION_OF_NORMAL = 0.8  # an offer that quotes [NORMAL] must be at least 20% below it
PLACEHOLDER_RE = re.compile(r"\[(PRICE|NORMAL|NAME)\]")
OFFER_IDS = [("small", "small_jobs", "Small jobs hour"), ("safety", "safety_check", "Safety check"),
             ("power", "power_points", "Power points"), ("heat", "heat_pump", "Heat pump"),
             ("cctv", "cctv", "CCTV"), ("wi", "wifi", "Wi-Fi cable"), ("bathroom", "bathroom_fan", "Bathroom fan")]


def die(msg):
    print("BLOCK: " + msg, file=sys.stderr)
    sys.exit(2)


def parse_suggested(raw, label):
    s = raw.strip().lower().rstrip(".")
    if s == "none":
        return None
    if s == "first hour":
        return {"type": "normal"}
    m = re.fullmatch(r"(\d+)% off first hour", s)
    if m:
        return {"type": "percent_off_normal", "percent": int(m.group(1))}
    m = re.fullmatch(r"\$(\d+(?:\.\d{1,2})?)", s)
    if m:
        return {"type": "fixed", "amount": float(m.group(1))}
    die(f"{label}: cannot read 'Suggested price: {raw}'. Use none, $180, first hour or 25% off first hour.")


def parse_bank(path):
    """Offer Bank saved from Notion. Notion escapes characters with a backslash, so those are stripped first.
    Each offer has a bold header "Name ~ Suggested price: X", then Subject: and Offer: lines.
    After the last offer, a bold "Reply/CTA line" header, with the text on the same or the next line."""
    with open(path, encoding="utf-8") as f:
        text = re.sub(r"\\(.)", r"\1", f.read())
    offers, cur, reply, in_reply = [], None, None, False
    for line in text.splitlines():
        line = line.strip()
        m = re.fullmatch(r"<b>(?:<u>)?\s*(.+?)\s*(?:</u>)?</b>(.*)", line)
        if m:
            head, rest = m.group(1), m.group(2)
            if re.match(r"reply", head, re.I):
                in_reply, cur = True, None
                reply = re.sub(r"(<br\s*/>)+$", "", rest.strip()).strip() or None
                continue
            in_reply = False
            name, _, price = head.partition("Suggested price:")
            key = re.sub(r"[^a-z]", "", name.lower())
            hit = next(((i, lab) for pre, i, lab in OFFER_IDS if key.startswith(pre)), None)
            cur = {"id": hit[0], "label": hit[1]} if hit else None
            if cur:
                if price.strip():
                    cur["suggested_raw"] = price.strip()
                offers.append(cur)
            continue
        if in_reply:
            if line and not reply:
                reply = re.sub(r"(<br\s*/>)+$", "", line).strip()
            continue
        for tag, field in (("Subject:", "subject"), ("Offer:", "offer"), ("Suggested price:", "suggested_raw")):
            if cur is not None and line.startswith(tag):
                cur[field] = line[len(tag):].strip()
    ids = [o["id"] for o in offers]
    if ids != [i for _, i, _ in OFFER_IDS]:
        die("bank.md must hold these 7 offers in this order: " + ", ".join(i for _, i, _ in OFFER_IDS)
            + ". Found: " + (", ".join(ids) or "none"))
    for o in offers:
        for field in ("subject", "offer", "suggested_raw"):
            if not o.get(field):
                die(f"{o['label']} has no {field.replace('_raw', '').replace('suggested', 'Suggested price')} in bank.md.")
        o["suggested"] = parse_suggested(o.pop("suggested_raw"), o["label"])
        o["uses_normal"] = "[NORMAL]" in o["offer"]
    if not reply:
        die("bank.md has no Reply/CTA line.")
    return {"offers": offers, "reply_cta": reply}


def money(x):
    return f"${int(x):,}" if x == int(x) else f"${x:,.2f}"


def round5(x):
    return int(math.floor(x / 5 + 0.5) * 5)


def parse_number(raw):
    """Dollar amount from 12, 12.5, '$1,200', '210 +GST' or 'reprice $210'. None if it is not a number."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    s = str(raw).lower()
    s = re.sub(r"\breprice\b|\+?\s*gst|[$,\s]", "", s)
    return float(s) if re.fullmatch(r"\d+(\.\d{1,2})?", s) else None


def parse_answer(raw):
    """('yes',) / ('no',) / ('blank',) / ('price', n). Raises ValueError for anything else."""
    if raw is None or str(raw).strip() == "":
        return ("blank",)
    s = str(raw).strip().lower()
    if s in ("yes", "y"):
        return ("yes",)
    if s in ("no", "n"):
        return ("no",)
    n = parse_number(raw)
    if n is None or n <= 0:
        raise ValueError(raw)
    return ("price", n)


def suggested_price(offer, first_hour):
    s = offer.get("suggested")
    if not s:
        return None
    if s["type"] == "fixed":
        return float(s["amount"])
    if first_hour is None:
        return None
    if s["type"] == "normal":
        return float(first_hour)
    if s["type"] == "percent_off_normal":
        return float(round5(first_hour * (1 - s["percent"] / 100)))
    raise ValueError("unknown suggested type " + s["type"])


def build(inp, bank):
    first_hour = parse_number(inp["first_hour"]) if str(inp.get("first_hour", "")).strip() else None
    name = str(inp.get("answers_phone", "")).strip()
    answers = inp.get("offers", {})
    if not name and any("[NAME]" in t for t in [bank["reply_cta"]] + [o["offer"] for o in bank["offers"]]):
        die("answers_phone is empty. The bank uses [NAME]. Get it from the Client Record, People.")

    live, open_client, open_internal, notes = [], [], [], []
    asked_first_hour = False

    bad = [k for k in answers if k not in {o["id"] for o in bank["offers"]}]
    if bad:
        die("unknown offer id(s) in offers_input.json: " + ", ".join(bad))

    for o in bank["offers"]:
        try:
            ans = parse_answer(answers.get(o["id"]))
        except ValueError as e:
            die(f"cannot read the answer for {o['id']}: {e}. Use yes, no or a dollar amount.")
        if ans[0] == "no":
            continue
        if ans[0] == "blank":
            open_client.append(f"{o['label']}: no answer yet. Yes, No, or your own price?")
            continue

        if ans[0] == "price":
            price = ans[1]
        else:
            price = suggested_price(o, first_hour)
            if price is None:
                if o.get("suggested") is None:
                    open_client.append(f"{o['label']}: you said Yes but we need your price. What do you charge for it?")
                else:
                    if not asked_first_hour:
                        open_client.append("What does a customer pay for the first hour, call-out included?")
                        asked_first_hour = True
                continue

        normal = None
        if o.get("uses_normal"):
            if first_hour is None:
                if not asked_first_hour:
                    open_client.append("What does a customer pay for the first hour, call-out included?")
                    asked_first_hour = True
                continue
            normal = first_hour
            if price > normal * MAX_FRACTION_OF_NORMAL + 1e-9:
                open_client.append(f"{o['label']}: the price must be at least 20% below your normal first hour "
                                   f"({money(normal)}). What price works?")
                continue

        text = o["offer"].replace("[PRICE]", money(price))
        if normal is not None:
            text = text.replace("[NORMAL]", money(normal))
        live.append((o, o["subject"], text, price, normal))

    chosen = live[:SLOTS]
    values = {}
    for i in range(1, SLOTS + 1):
        if i <= len(chosen):
            values[f"subject_{i}"], values[f"offer_{i}"] = chosen[i - 1][1], chosen[i - 1][2]
        else:
            values[f"subject_{i}"], values[f"offer_{i}"] = "", ""
    values["reply_cta"] = bank["reply_cta"].replace("[NAME]", name)

    if len(chosen) < SLOTS:
        open_client.append(f"Only {len(chosen)} of {SLOTS} special offers are live. "
                           "Pick another one so all 4 emails go out.")

    left = [f"{k} still has {m.group(0)}" for k, v in values.items() for m in PLACEHOLDER_RE.finditer(v)]
    if left:
        die("placeholders left over: " + "; ".join(left))

    for i, (o, _, _, price, normal) in enumerate(chosen, 1):
        extra = f" (normal {money(normal)})" if normal is not None else ""
        notes.append(f"  slot {i}: {o['id']} at {money(price)}{extra}")
    spare = [c[0]["id"] for c in live[SLOTS:]]
    if spare:
        notes.append("  live but not used (only 4 slots): " + ", ".join(spare))
    return values, open_client, open_internal, notes, len(chosen)


def main():
    p = argparse.ArgumentParser(description="Build the special-offer custom values for one client.")
    p.add_argument("--input", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--bank", required=True, help="the Offer Bank from Notion, saved verbatim")
    args = p.parse_args()

    with open(args.input, encoding="utf-8") as f:
        inp = json.load(f)
    bank = parse_bank(args.bank)

    values, open_client, open_internal, notes, n = build(inp, bank)
    out = {"values": values, "_open_client": open_client, "_open_internal": open_internal, "_loop_ready": n == SLOTS}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)

    print(f"OFFERS written to {args.out}")
    print("\n".join(notes))
    for q in open_client:
        print("  OPEN FOR THE CLIENT: " + q)
    print(f"LOOP READY: all {SLOTS} slots filled." if n == SLOTS
          else f"LOOP NOT READY: {n} of {SLOTS} slots filled. Do not load contacts into the Special Email Loop yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
