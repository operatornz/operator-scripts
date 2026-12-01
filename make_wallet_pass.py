#!/usr/bin/env python3
"""
make_wallet_pass.py  -  make the client's Apple Wallet / Google Wallet "scan to leave a review" card (walletwallet.dev).

The key is read from the WALLETWALLET_KEY environment variable and is never printed or saved.
Run it through Proton Pass, like every other secret:

  WALLETWALLET_KEY='pass://client_tokens/walletwallet.dev/API Key' pass-cli run -- \
      python3 make_wallet_pass.py --values values.json --out wallet [--review-url URL] [--dry-run]

--values       a custom values export. Uses seo_business_name, brand_color and google_review_url.
--review-url   the full review link from GHL (Reputation > settings). Overrides google_review_url.
--out          folder for the files: <out>/pass.pkpass and <out>/pass.json (serial, share link, Google link)
--dry-run      print the request body and stop. No key needed, nothing is sent.

The QR code opens the client's Google review form. The share link (shareUrl) opens an install page that shows the
right Add to Wallet button for the phone. Send that link to the client.
"""

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request

API = "https://api.walletwallet.dev/api/passes"
UA = "operator-onboarding/1.0"


def load_values(path):
    d = json.load(open(path, encoding="utf-8"))
    return d.get("values", d) if isinstance(d, dict) else {}


def pick_preset(hex_color):
    """Closest free colorPreset to the brand colour. Custom hex needs the Pro plan."""
    try:
        h = hex_color.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:
        return "dark"
    presets = {"blue": (37, 99, 235), "green": (22, 163, 74), "red": (220, 38, 38), "purple": (147, 51, 234),
               "orange": (234, 88, 12), "dark": (30, 30, 30)}
    return min(presets, key=lambda k: sum((a - c) ** 2 for a, c in zip((r, g, b), presets[k])))


def build_body(values, review_url):
    name = values.get("seo_business_name") or values.get("business_name") or ""
    if not name:
        sys.exit("seo_business_name is empty in the values file")
    if not review_url:
        sys.exit("no review link: pass --review-url or fill google_review_url")
    return {
        "logoText": name[:64],
        "organizationName": name[:64],
        "description": f"Review {name} on Google"[:128],
        "primaryFields": [{"label": "Happy with the job?", "value": "Scan to leave a Google review"}],
        "barcodeFormat": "QR",
        "barcodeValue": review_url,
        "barcodeAltText": "",
        "colorPreset": pick_preset(values.get("brand_color", "")),
        "sharingProhibited": False,
    }


def main():
    ap = argparse.ArgumentParser(description="Make the client's review QR wallet card.")
    ap.add_argument("--values", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--review-url")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    values = load_values(a.values)
    body = build_body(values, a.review_url or values.get("google_review_url", ""))
    if a.dry_run:
        print(json.dumps(body, indent=2))
        print("\nDRY RUN. Nothing sent.")
        return 0

    key = os.environ.get("WALLETWALLET_KEY", "")
    if not key.startswith("ww_live_"):
        sys.exit("WALLETWALLET_KEY is not set. Run through pass-cli (see the top of this file).")
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", UA)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"WalletWallet returned {e.code}: {e.read().decode()[:300]}")

    os.makedirs(a.out, exist_ok=True)
    if res.get("applePass"):
        with open(os.path.join(a.out, "pass.pkpass"), "wb") as f:
            f.write(base64.b64decode(res["applePass"]))
    keep = {k: res.get(k) for k in ("serialNumber", "shareUrl", "googleSaveUrl")}
    keep["reviewUrl"] = body["barcodeValue"]
    json.dump(keep, open(os.path.join(a.out, "pass.json"), "w"), indent=2)
    print("Made the pass.")
    print("  Share link (send this to the client):", keep["shareUrl"])
    print("  Files:", a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
