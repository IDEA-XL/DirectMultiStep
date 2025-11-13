#!/usr/bin/env python3
"""
Check whether each children SMILES in a retrosynthesis result JSON is purchasable.

Heuristic used: query PubChem PUG REST to map SMILES -> CID, then query PUG View
for the "Chemical Vendors" section. If that section exists and contains a true
boolean value, we treat the compound as purchasable (commercial sources exist).

This avoids vendor-specific APIs and API keys while remaining reasonably accurate.
"""
import argparse
import json
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import requests


PUBCHEM_CID_BY_SMILES = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/{smiles}/cids/JSON"
)
PUBCHEM_VENDORS_BY_CID = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/{cid}/JSON/?heading=Chemical%20Vendors"
)


def iter_children_smiles(tree: Dict[str, Any]) -> Iterable[str]:
    """Yield every SMILES string that appears under a `children` array (recursively)."""
    children = tree.get("children") or []
    for child in children:
        smi = child.get("smiles")
        if isinstance(smi, str) and smi.strip():
            yield smi.strip()
        # Recurse further
        yield from iter_children_smiles(child)


def get_first_cid_for_smiles(smiles: str, session: requests.Session, timeout: float = 20.0) -> Optional[int]:
    url = PUBCHEM_CID_BY_SMILES.format(smiles=urllib.parse.quote(smiles, safe=""))
    r = session.get(url, timeout=timeout)
    if not r.ok:
        return None
    try:
        data = r.json()
        cids = (data.get("IdentifierList", {}) or {}).get("CID", [])
        if cids:
            cid = int(cids[0])
            # PubChem sometimes returns 0 for problematic identifiers; treat as not found
            return cid if cid > 0 else None
    except Exception:
        return None
    return None


def has_pubchem_vendors(cid: int, session: requests.Session, timeout: float = 20.0) -> Optional[bool]:
    url = PUBCHEM_VENDORS_BY_CID.format(cid=cid)
    r = session.get(url, timeout=timeout)
    if r.status_code == 404:
        # No vendors section
        return False
    if not r.ok:
        return None
    try:
        rec = r.json().get("Record", {})
        sections = rec.get("Section", [])
        if not sections:
            return False
        sec0 = sections[0]
        info = sec0.get("Information", [])
        # PubChem returns a single Information item with a Boolean value [true] if vendors exist
        # Be defensive in case of schema changes.
        for item in info:
            val = item.get("Value", {})
            if isinstance(val, dict) and "Boolean" in val:
                arr = val.get("Boolean") or []
                if isinstance(arr, list) and arr:
                    return bool(arr[0])
        # If schema unexpected but section exists, assume vendors unknown
        return None
    except Exception:
        return None


def check_accessible(smiles: str, session: requests.Session) -> Tuple[str, str]:
    """
    Return (status, detail) for a SMILES.
    status in {"purchasable", "not_found", "no_vendors", "error"}.
    detail is a short note to help debug/report.
    """
    cid = get_first_cid_for_smiles(smiles, session)
    if cid is None:
        return ("not_found", "no PubChem CID")
    has_vendors = has_pubchem_vendors(cid, session)
    if has_vendors is True:
        return ("purchasable", f"CID {cid} has vendor listings")
    if has_vendors is False:
        return ("no_vendors", f"CID {cid} has no vendor section")
    return ("error", f"CID {cid} vendor lookup error")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", "-i", default="result.json", help="Path to retrosynthesis result JSON (default: result.json)")
    ap.add_argument("--sleep", type=float, default=0.2, help="Delay between network requests in seconds (default: 0.2)")
    ap.add_argument("--json-out", default=None, help="Optional path to write a machine-readable JSON report")
    ap.add_argument(
        "--stock-file",
        default=str(Path("data/compounds/buyables-stock.txt")),
        help="Path to a newline-delimited list of purchasable SMILES to short-circuit lookups",
    )
    args = ap.parse_args()

    with open(args.input, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Collect unique SMILES under children
    smiles_list = list(iter_children_smiles(data))
    unique_smiles: List[str] = []
    seen: Set[str] = set()
    for s in smiles_list:
        if s not in seen:
            seen.add(s)
            unique_smiles.append(s)

    # Load local stock list if present
    stock_set: Set[str] = set()
    if args.stock_file:
        stock_path = Path(args.stock_file)
        if stock_path.is_file():
            with open(stock_path, "r", encoding="utf-8") as sf:
                for line in sf:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    stock_set.add(s)

    session = requests.Session()
    results: Dict[str, Dict[str, str]] = {}
    failures = 0

    for smi in unique_smiles:
        # First try local stock list
        if smi in stock_set:
            status, detail = ("purchasable", "found in stock file")
        else:
            status, detail = check_accessible(smi, session)
        results[smi] = {"status": status, "detail": detail}
        if status != "purchasable":
            failures += 1
        print(f"{smi}\t{status}\t{detail}")
        # be polite to PubChem
        if status != "purchasable":
            # only sleep after network lookups; local hits skip or have negligible time
            time.sleep(args.sleep)

    print("----")
    total = len(unique_smiles)
    purch = sum(1 for r in results.values() if r["status"] == "purchasable")
    print(f"Checked {total} unique children SMILES; purchasable: {purch}; non-purchasable/unknown: {total - purch}")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({
                "input": args.input,
                "summary": {"total": total, "purchasable": purch, "non_purchasable_or_unknown": total - purch},
                "results": results,
            }, f, indent=2, ensure_ascii=True)

    # Exit non-zero if any failures to ease CI usage
    return 0 if failures == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
