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
WAYUP_SCRIPT = "a76f0fb801a29f591e9871576508d85b0b5f3c38774f65032f58fdad"
JPG3_SCRIPT = "c727443d77df6cff95dca383994f4c3024d03ff56b02ecc22b0f3f65"     # Dec 16: jpg.store v3 listings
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


def kget(path, q=""):
    for i in range(6):
        r = S.get(f"{KOIOS}/{path}{q}", timeout=180)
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
        if "list" in datum["fields"][0]:
            return sum(int(p["fields"][1]["int"]) for p in datum["fields"][0]["list"])
        tot = 0                                              # Dec 16: jpg.store older contract - [{policy: Constr0[0, {name: qty}]}]
        for p in datum["fields"][1]["list"]:
            for e in p["fields"][1]["map"]:
                for f in e["v"]["fields"][1]["map"]:
                    if e["k"]["bytes"] or f["k"]["bytes"]:
                        return None                          # asks for tokens, not ADA
                    tot += int(f["v"]["int"])
        return tot
    except Exception:  # noqa: BLE001
        return None


def slim(address, datum, asset_hexes, traits, u=None):
    """One listing in the small public format the page reads (cglib still does the pool and price maths).
    Dec 16: + ref / lovelace / datum hash / market ("w" WayUp, "j3" jpg.store v3) so the sweep can buy jpg.store listings."""
    pay = payout(datum)
    if pay is None:
        return None
    extra = {}
    if u:
        extra = {"ref": f"{u['tx_hash']}#{u['tx_index']}", "lv": u.get("value"), "dh": u.get("datum_hash"), "m": u.get("m", "w")}
        if DBYTES.get(u.get("datum_hash")):
            extra["db"] = DBYTES[u["datum_hash"]]               # the page can't look these up on Koios
    return {"address": address, **extra,
            "datum": {"fields": [{"list": [{"fields": [None, {"int": pay}]}]}]},
            "assets": [{"hex": h, "md": {bytes.fromhex(h).decode("utf-8", "replace"): traits.get(h, {})}} for h in asset_hexes]}


def update_rewards():
    """Dec 8: rug-pool HOSKY rates (hosky.io, the same numbers its Rug Pools page shows) + HOSKY/ADA prices
    (CoinGecko). hosky.io is asked at most every 6 hours - rates change once per epoch (5 days)."""
    try:
        old = json.load(open(OUT)).get("rewards") or {}         # kept inside market.json (no extra file to commit)
    except Exception:  # noqa: BLE001
        old = {}
    now = time.time()
    out = dict(old)
    if now - old.get("pools_fetched", 0) > 6 * 3600:
        try:
            r = S.get("https://hosky.io/api/rugpools?type=rewards", timeout=30,
                      headers={"User-Agent": "potatomatic (github.com/spuds-coder/potatomatic)"})
            r.raise_for_status()
            rows = r.json()
            out["epoch"] = max(x["epoch"] for x in rows)
            out["pools"] = {x["pool_name"]: {"hosky_per_ada": x["hoskyada"], "hosky_per_nft_unit": x["hoskynft"]}
                            for x in rows if x["epoch"] == out["epoch"]}
            out["pools_fetched"] = now
        except Exception as e:  # noqa: BLE001
            print("rug pool rates not updated:", str(e)[:120])
    if now - old.get("price_fetched", 0) > 3600:
        try:
            j = S.get("https://api.coingecko.com/api/v3/simple/price",
                      params={"ids": "hosky,cardano", "vs_currencies": "usd"}, timeout=30).json()
            out["hosky_usd"], out["ada_usd"] = j["hosky"]["usd"], j["cardano"]["usd"]
            out["price_fetched"] = now
        except Exception as e:  # noqa: BLE001
            print("prices not updated:", str(e)[:120])
    if out != old:
        out["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        print(f"rewards: epoch {out.get('epoch')}, {len(out.get('pools', {}))} pools")
    REW.clear(); REW.update(out)


REW = {}
DBYTES = {}


def write(listings):
    j = {"scanned": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "listings": listings}
    if not REW:
        try:
            REW.update(json.load(open(OUT)).get("rewards") or {})
        except Exception:  # noqa: BLE001
            pass
    if REW:
        j["rewards"] = REW
    json.dump(j, open(OUT, "w"), separators=(",", ":"))
    print(f"{len(listings)} listings, {sum(len(l['assets']) for l in listings)} cash grabs -> market.json")


JPG2_PREFIX = "addr1zxgx3far7qygq0k6epa0zcvcvrevmn0ypsnfsue94nsn3t"   # jpg.store's older contract (script 9068a7a3...)


def jpg2_rows(kpost_fn, kget_fn, log=print):
    """Dec 16: jpg.store older-contract (v2) Cash Grab listings, from the chain only. Its UTxO set is too big for
    credential/address queries (504), so: 1) which cash grabs sit at its address (policy holder list, ~30 s per
    1000), 2) their UTxOs (asset_utxos, 20 at a time)."""
    names, off = [], 0
    while True:
        page = kget_fn("policy_asset_addresses", f"?_asset_policy={POLICY}&payment_address=like.{JPG2_PREFIX}*&offset={off}&limit=500")
        names += [p["asset_name"] for p in page]
        off += len(page)
        if len(page) < 500:
            break
    names = sorted(set(names))
    rows, seen = [], set()
    for i in range(0, len(names), 20):
        for u in kpost_fn("asset_utxos", {"_asset_list": [[POLICY, n] for n in names[i:i + 20]], "_extended": True},
                          "?select=tx_hash,tx_index,address,value,datum_hash,inline_datum,asset_list"):
            ref = f"{u['tx_hash']}#{u['tx_index']}"
            if ref in seen or not str(u.get("address", "")).startswith(JPG2_PREFIX) or not u.get("datum_hash"):
                continue
            seen.add(ref)
            u["m"] = "j2"
            rows.append(u)
    log(f"jpg.store older contract: {len(rows)} listings holding {len(names)} cash grabs")
    return rows


def pd_json(b, i=0):
    """Plutus-data CBOR -> Koios-style JSON ({constructor, fields} / {list} / {map} / {bytes} / {int})."""
    ib = b[i]; i += 1; mt, ai = ib >> 5, ib & 31
    def arg():
        nonlocal i
        if ai < 24:
            return ai
        sz = {24: 1, 25: 2, 26: 4, 27: 8}[ai]; v = int.from_bytes(b[i:i + sz], "big"); i += sz; return v
    if mt == 6:
        t = arg(); inner, i = pd_json(b, i)
        if t == 102:
            return {"constructor": inner["list"][0]["int"], "fields": inner["list"][1]["list"]}, i
        if t in (2, 3):
            n = int(inner["bytes"], 16) if inner["bytes"] else 0
            return {"int": n if t == 2 else -1 - n}, i
        return {"constructor": t - 121 if t < 1280 else t - 1280 + 7, "fields": inner["list"]}, i
    if mt == 4:
        a = []
        if ai == 31:
            while b[i] != 0xff:
                x, i = pd_json(b, i); a.append(x)
            return {"list": a}, i + 1
        for _ in range(arg()):
            x, i = pd_json(b, i); a.append(x)
        return {"list": a}, i
    if mt == 5:
        m = []
        if ai == 31:
            while b[i] != 0xff:
                k, i = pd_json(b, i); v, i = pd_json(b, i); m.append({"k": k, "v": v})
            return {"map": m}, i + 1
        for _ in range(arg()):
            k, i = pd_json(b, i); v, i = pd_json(b, i); m.append({"k": k, "v": v})
        return {"map": m}, i
    if mt == 2:
        if ai == 31:
            out = b""
            while b[i] != 0xff:
                x, i = pd_json(b, i); out += bytes.fromhex(x["bytes"])
            return {"bytes": out.hex()}, i + 1
        n = arg(); return {"bytes": b[i:i + n].hex()}, i + n
    if mt == 0:
        return {"int": arg()}, i
    if mt == 1:
        return {"int": -1 - arg()}, i
    raise ValueError("not plutus data")


def datums_from_metadata(kpost_fn, want):
    """Dec 16: jpg.store often keeps a listing's datum only in the listing tx's metadata (hex in 64-char chunks,
    several datums joined by ','), so Koios' datum_info doesn't know it. want = {datum_hash: listing_tx_hash}.
    Returns {datum_hash: (hex, json)} - only datums whose blake2b-256 matches the hash on chain."""
    import hashlib
    found, txs = {}, sorted(set(want.values()))
    for i in range(0, len(txs), 25):
        for t in kpost_fn("tx_metadata", {"_tx_hashes": txs[i:i + 25]}):
            md = t.get("metadata") or {}
            keys = sorted((k for k in md if str(k).isdigit() and str(k) != "30" and isinstance(md[k], str)), key=int)
            for part in "".join(md[k] for k in keys).split(","):
                try:
                    raw = bytes.fromhex(part.strip())
                except ValueError:
                    continue
                h = hashlib.blake2b(raw, digest_size=32).hexdigest()
                if h in want and h not in found:
                    try:
                        found[h] = (raw.hex(), pd_json(raw)[0])
                    except Exception:  # noqa: BLE001
                        pass
    return found


def scan():
    # Dec 7: ask for the WayUp contract's UTxOs that hold a cash grab directly (about 6 s). The old holder-list
    # query timed out on the free service.
    flt = "asset_list=cs." + json.dumps([{"policy_id": POLICY}], separators=(",", ":"))
    rows, off = [], 0
    while True:
        page = kpost("credential_utxos", {"_payment_credentials": [WAYUP_SCRIPT], "_extended": True},
                     f"?{flt}&select=tx_hash,tx_index,address,value,datum_hash,inline_datum,asset_list&offset={off}&limit=1000")
        rows += page; off += len(page)
        if len(page) < 1000:
            break
    rows = [u for u in rows if str(u.get("address", "")).startswith(CONTRACT_PREFIX)]
    try:                                                     # Dec 16: jpg.store v3 contract (~70 s)
        joff = 0
        while True:
            page = kpost("credential_utxos", {"_payment_credentials": [JPG3_SCRIPT], "_extended": True},
                         f"?{flt}&select=tx_hash,tx_index,address,value,datum_hash,inline_datum,asset_list&offset={joff}&limit=1000")
            for u in page:
                u["m"] = "j3"
            rows += page; joff += len(page)
            if len(page) < 1000:
                break
        print(f"jpg.store v3: {sum(1 for u in rows if u.get('m') == 'j3')} listings ({time.time() - START:.0f}s)")
    except Exception as e:  # noqa: BLE001
        print("jpg.store scan skipped:", str(e)[:120])
    try:
        rows += jpg2_rows(kpost, kget)
    except Exception as e:  # noqa: BLE001
        print("jpg.store older-contract scan skipped:", str(e)[:120])
    print(f"{len(rows)} WayUp listings holding {sum(1 for u in rows for a in u['asset_list'] if a['policy_id'] == POLICY)} cash grabs ({time.time() - START:.0f}s)")
    hashes = sorted({u["datum_hash"] for u in rows if u.get("datum_hash") and not u.get("inline_datum")})
    datums = {}
    for i in range(0, len(hashes), 20):
        for d in kpost("datum_info", {"_datum_hashes": hashes[i:i + 20]}):
            datums[d["datum_hash"]] = d.get("value")
    try:
        traits = json.load(open(CACHE))
    except Exception:  # noqa: BLE001
        traits = {}
    miss = {u["datum_hash"]: u["tx_hash"] for u in rows if u.get("m") in ("j2", "j3") and u.get("datum_hash") and not datums.get(u["datum_hash"])}
    if miss:                                                 # Dec 16: jpg.store datums kept in tx metadata
        try:
            for h, (hx, js) in datums_from_metadata(kpost, miss).items():
                datums[h] = js; DBYTES[h] = hx
            print(f"jpg.store prices from metadata: {len(DBYTES)}/{len(miss)}")
        except Exception as e:  # noqa: BLE001
            print("jpg.store metadata prices skipped:", str(e)[:120])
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
        s = slim(u["address"], d, [a["asset_name"] for a in u["asset_list"]], traits, u)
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
        update_rewards()
        scan()
