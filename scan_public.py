"""
scan_public.py - builds market.json for the public Potatomatic site.

Reads public Cardano chain data (Koios) only: which HOSKY C(ash grab) NFTs are listed on WayUp, their prices
and their traits. No wallets, no keys. GitHub Actions runs it every 15 minutes and commits market.json.

  python scan_public.py                     # full scan -> market.json
  python scan_public.py --from full.json    # convert a potato_server.py market.json (for testing)
"""
import json, os, sys, time
from datetime import datetime, timezone

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
KOIOS = "https://api.koios.rest/api/v1"
POLICY = "a5bb0e5bb275a573d744a021f9b3bff73595468e002755b447e01559"
CONTRACT_PREFIX = "addr1zxnk7racqx3f7kg7npc4weggmpdskheu8pm57egr9av0mt"   # every WayUp listing address starts with this
FIELDS = ["version", "background", "fur", "eyes", "ear_decoration", "hat", "neck", "mouth", "mouth_decoration", "glasses", "frame"]
OUT = os.path.join(HERE, "market.json")
CACHE = os.path.join(HERE, "traits_cache.json")
S = requests.Session()
START = time.time()
sys.stdout.reconfigure(line_buffering=True)   # show progress lines live in the GitHub log
TRAIT_BUDGET = 18 * 60   # stop looking up new traits after ~18 min so the run always finishes and saves its progress


def kpost(path, body, q=""):
    for i in range(6):
        r = S.post(f"{KOIOS}/{path}{q}", json=body, timeout=180)
        if r.status_code in (429, 502, 503, 504):
            time.sleep(10 * (i + 1)); continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("chain data service busy")


def norm(k):
    import re
    return re.sub(r"^_|_$", "", re.sub(r"[^a-z]+", "_", str(k).lower()))


def flat_traits(md, name_hex):
    """Same as cglib traitsFromMetadata: CIP-25 metadata -> {field: value}."""
    try:
        node = md.get("721") or md
        node = node.get(POLICY) or node
        nm = bytes.fromhex(name_hex).decode("utf-8", "replace")
        a = node.get(nm) or node.get(name_hex) or (list(node.values())[0] if len(node) == 1 else None)
        flat = {}

        def walk(d):
            if isinstance(d, list):
                for x in d:
                    if isinstance(x, dict) and "trait_type" in x:
                        flat[norm(x["trait_type"])] = str(x.get("value"))
                    else:
                        walk(x)
            elif isinstance(d, dict):
                for k, v in d.items():
                    if isinstance(v, (dict, list)):
                        walk(v)
                    elif v is not None and v != "" and v != "None":
                        flat[norm(k)] = v if isinstance(v, str) else json.dumps(v)
        walk(a or {})
        return {f: flat[f] for f in FIELDS if f in flat}
    except Exception:  # noqa: BLE001
        return {}


def payout(datum):
    try:
        return sum(int(p["fields"][1]["int"]) for p in datum["fields"][0]["list"])
    except Exception:  # noqa: BLE001
        return None


def slim(address, datum, asset_hexes, traits):
    """One listing in the small public format the page reads (cglib still does the pool and price maths)."""
    pay = payout(datum)
    if pay is None:
        return None
    return {"address": address,
            "datum": {"fields": [{"list": [{"fields": [None, {"int": pay}]}]}]},
            "assets": [{"hex": h, "md": {bytes.fromhex(h).decode("utf-8", "replace"): traits.get(h, {})}} for h in asset_hexes]}


def write(listings):
    j = {"scanned": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "listings": listings}
    json.dump(j, open(OUT, "w"), separators=(",", ":"))
    print(f"{len(listings)} listings, {sum(len(l['assets']) for l in listings)} cash grabs -> market.json")


def scan():
    # Dec 7: the server-side address filter stopped at exactly 500 rows, so read every holder of the collection
    # (stable order, page by page) and keep the WayUp contract addresses here.
    allrows, off = [], 0
    while True:
        page = kpost("policy_asset_addresses", {"_asset_policy": POLICY},
                     f"?select=asset_name,payment_address&order=asset_name.asc,payment_address.asc&offset={off}&limit=1000")
        if not page:
            break
        allrows += page; off += len(page)
        print(f"  holdings read: {len(allrows)} ({time.time() - START:.0f}s)")
    held = [h for h in allrows if str(h.get("payment_address", "")).startswith(CONTRACT_PREFIX)]
    addrs = sorted({h["payment_address"] for h in held})
    print(f"{len(allrows)} cash grab holdings read; {len(held)} listed on WayUp at {len(addrs)} seller addresses")
    rows = []
    for i in range(0, len(addrs), 25):
        uoff = 0
        while True:
            page = kpost("address_utxos", {"_addresses": addrs[i:i + 25], "_extended": True}, f"?offset={uoff}&limit=500")
            rows += [u for u in page if any(a["policy_id"] == POLICY for a in u.get("asset_list") or [])]
            uoff += len(page)
            if len(page) < 500:
                break
        print(f"  sellers {min(i + 25, len(addrs))}/{len(addrs)}: {len(rows)} listings ({time.time() - START:.0f}s)")
    hashes = sorted({u["datum_hash"] for u in rows if u.get("datum_hash") and not u.get("inline_datum")})
    datums = {}
    for i in range(0, len(hashes), 20):
        for d in kpost("datum_info", {"_datum_hashes": hashes[i:i + 20]}):
            datums[d["datum_hash"]] = d.get("value")
    try:
        traits = json.load(open(CACHE))
    except Exception:  # noqa: BLE001
        traits = {}
    names = sorted({a["asset_name"] for u in rows for a in u["asset_list"] if a["policy_id"] == POLICY})
    todo = [n for n in names if n not in traits]
    print(f"{len(names)} listed cash grabs, {len(todo)} need traits looked up")
    for i in range(0, len(todo), 10):                         # Koios refuses big asset_info requests (413)
        if time.time() - START > TRAIT_BUDGET:
            print(f"time budget reached: {len(todo) - i} traits left for the next run (shown as 'check' until then)")
            break
        for a in kpost("asset_info", {"_asset_list": [[POLICY, n] for n in todo[i:i + 10]]}):
            traits[a["asset_name"]] = flat_traits(a.get("minting_tx_metadata") or {}, a["asset_name"])
        if i % 200 == 0:
            print(f"  traits {i}/{len(todo)} ({time.time() - START:.0f}s)")
            json.dump(traits, open(CACHE, "w"), separators=(",", ":"), sort_keys=True)
    json.dump(traits, open(CACHE, "w"), separators=(",", ":"), sort_keys=True)   # traits never change: keep them
    out = []
    for u in rows:
        if any(a["policy_id"] != POLICY for a in u["asset_list"]):
            continue                                         # mixed-collection bundles: skip
        d = (u.get("inline_datum") or {}).get("value") or datums.get(u.get("datum_hash"))
        s = slim(u["address"], d, [a["asset_name"] for a in u["asset_list"]], traits)
        if s:
            out.append(s)
    write(out)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--from":
        full = json.load(open(sys.argv[2]))
        out = []
        for l in full["listings"]:
            tr = {a["hex"]: flat_traits(a.get("md") or {}, a["hex"]) for a in l["assets"]}
            s = slim(l["address"], l["datum"], [a["hex"] for a in l["assets"]], tr)
            if s:
                out.append(s)
        write(out)
    else:
        scan()
