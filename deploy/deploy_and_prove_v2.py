import base64
import hashlib
import json
import pathlib
import subprocess
import time
from datetime import datetime, timezone

import requests
from genlayer_py import create_account, create_client
from genlayer_py.chains import studionet
from genlayer_py.types import TransactionHashVariant

ENDPOINT = "https://studio.genlayer.com/api"
EXPLORER_BASE = "https://explorer-studio.genlayer.com"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _git_info() -> tuple[str, str]:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    remote = subprocess.check_output(["git", "remote", "get-url", "origin"], text=True).strip()
    if remote.endswith(".git"):
        remote = remote[:-4]
    return sha, remote


def _hex_hash(tx_hash) -> str:
    h = tx_hash.hex() if isinstance(tx_hash, (bytes, bytearray)) else str(tx_hash)
    return h if h.startswith("0x") else f"0x{h}"


def _send_with_retry(fn, max_attempts: int = 6):
    last_err = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as err:
            last_err = err
            if attempt < max_attempts - 1:
                time.sleep((attempt + 1) * 4)
                continue
            raise last_err


def _make_client():
    acct = create_account()
    client = create_client(chain=studionet, endpoint=ENDPOINT, account=acct)
    return client, acct


def _fees(client) -> dict:
    est = _send_with_retry(lambda: client.estimate_transaction_fees())
    return {"distribution": est["distribution"], "feeValue": est["feeValue"]}


def _wait_finalized(client, tx_hash):
    return _send_with_retry(
        lambda: client.wait_for_transaction_receipt(
            transaction_hash=tx_hash, wait_until="finalized", interval=3000, retries=120, full_transaction=True
        )
    )


def _summarize(tx_hex: str, receipt: dict, label: str, expected_failure: bool = False) -> dict:
    cd = receipt.get("consensus_data") or {}
    lrs = cd.get("leader_receipt") or []
    exec_res = "UNKNOWN"
    err_msg = None
    if lrs and isinstance(lrs[0], dict):
        exec_res = str(lrs[0].get("execution_result", "UNKNOWN"))
        if exec_res != "SUCCESS":
            r = lrs[0].get("result")
            p = r.get("payload") if isinstance(r, dict) else None
            if isinstance(p, dict):
                p = p.get("readable") or str(p)
            err_msg = p or (lrs[0].get("genvm_result") or {}).get("stderr") or lrs[0].get("error")
    return {
        "label": label,
        "tx_hash": tx_hex,
        "explorer_url": f"{EXPLORER_BASE}/transactions/{tx_hex}",
        "expected_failure": expected_failure,
        "leader_execution_result": exec_res,
        "leader_error": err_msg,
        "votes": cd.get("votes") or {},
    }


def _write(client, addr: str, fn: str, args: list, label: str, records: list[dict], expected_failure: bool = False):
    _log(f"TX [{label}] {fn}({args})...")
    tx_hash = _send_with_retry(
        lambda: client.write_contract(address=addr, function_name=fn, args=args, value=0, leader_only=False, fees=_fees(client))
    )
    tx_hex = _hex_hash(tx_hash)
    receipt = _wait_finalized(client, tx_hash)
    rec = _summarize(tx_hex, receipt, label, expected_failure=expected_failure)
    records.append(rec)
    if expected_failure:
        if rec["leader_execution_result"] == "SUCCESS":
            raise RuntimeError(f"Expected failure for {label}, got SUCCESS")
        _log(f"  OK EXPECTED-FAIL [{label}] err={str(rec['leader_error'])[:80]} | tx={tx_hex}")
    else:
        if rec["leader_execution_result"] != "SUCCESS":
            raise RuntimeError(f"Unexpected failure for {label}: {rec}")
        _log(f"  OK [{label}] votes={len(rec['votes'])} | tx={tx_hex}")
    return rec


def _read(client, addr: str, fn: str, args: list):
    return _send_with_retry(
        lambda: client.read_contract(
            address=addr, function_name=fn, args=args, transaction_hash_variant=TransactionHashVariant.LATEST_FINAL
        )
    )


def _compute_commitment_hash(tender_id: int, vendor: str, price: int, url: str, summary: str, salt: str) -> str:
    canonical = json.dumps(
        [int(tender_id), str(vendor).strip().lower(), int(price), str(url), str(summary), str(salt)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main() -> None:
    commit_sha, repo_url = _git_info()
    contract_path = pathlib.Path("contracts/sealed_bid_procurement.py")
    local_bytes = contract_path.read_bytes()

    buyer_a_cl, buyer_a = _make_client()
    buyer_b_cl, buyer_b = _make_client()
    vendor_a_cl, vendor_a = _make_client()

    for ac in (buyer_a, buyer_b, vendor_a):
        _send_with_retry(lambda a=ac: buyer_a_cl.fund_account(address=a.address, amount=10**21))
    time.sleep(2)

    records: list[dict] = []
    _log("Deploying updated SealedBidProcurement...")
    dep_tx = _send_with_retry(
        lambda: buyer_a_cl.deploy_contract(
            code=contract_path.read_text(encoding="utf-8"), args=[], leader_only=False, fees=_fees(buyer_a_cl)
        )
    )
    dep_hex = _hex_hash(dep_tx)
    dep_rcpt = _wait_finalized(buyer_a_cl, dep_tx)
    dep_rec = _summarize(dep_hex, dep_rcpt, "deploy_sealed_bid_procurement")
    addr = dep_rcpt.get("recipient") or dep_rcpt.get("data", {}).get("contract_address")
    if not addr or dep_rec["leader_execution_result"] != "SUCCESS":
        raise RuntimeError(f"Deploy failed: {dep_rec}")
    dep_rec["contract_address"] = addr
    records.append(dep_rec)
    _log(f"  DEPLOYED -> {addr} | tx={dep_hex}")

    # Verify exact gen_getContractCode byte parity
    code_resp = _send_with_retry(
        lambda: requests.post(
            ENDPOINT, json={"jsonrpc": "2.0", "id": 1, "method": "gen_getContractCode", "params": [addr]}, timeout=20
        ).json()
    )
    onchain_bytes = base64.b64decode(code_resp["result"])
    if onchain_bytes != local_bytes:
        raise RuntimeError("On-chain code parity mismatch!")
    code_sha = hashlib.sha256(onchain_bytes).hexdigest()
    _log(f"  CODE PARITY EXACT MATCH: {len(onchain_bytes)} B | sha256={code_sha}")

    raw_base = f"https://raw.githubusercontent.com/khezzed/SealedBidProcurement/{commit_sha}/evidence"
    e1_url = f"{raw_base}/e1_vendor_a_hsm_datasheet.txt"

    # Correction 1 Demo: Unambiguous JSON commitment encoding (pipe boundary collision impossible)
    _log("\n=== Correction 1: Unambiguous Commitment Encoding Demo ===")
    h1 = _read(buyer_a_cl, addr, "get_commitment_hash", [1, vendor_a.address, 210, e1_url, "HSM|FIPS140-3", "salt1"])
    h2 = _read(buyer_a_cl, addr, "get_commitment_hash", [1, vendor_a.address, 210, e1_url, "HSM", "FIPS140-3|salt1"])
    local_h1 = _compute_commitment_hash(1, vendor_a.address, 210, e1_url, "HSM|FIPS140-3", "salt1")
    local_h2 = _compute_commitment_hash(1, vendor_a.address, 210, e1_url, "HSM", "FIPS140-3|salt1")
    assert h1 == local_h1 and h2 == local_h2 and h1 != h2
    _log(f"  DISTINCT HASHES CONFIRMED: h1={h1[:16]}... != h2={h2[:16]}...")

    # Open Tender 1 (60s commit, 180s reveal), commit with h1, then attempt spoofed reveal with shifted pipe boundary
    _write(buyer_a_cl, addr, "open_tender", ["Unambiguous Commit Demo", "FIPS 140-3 Level 3 HSM", 500, 60, 180], "t1_open_by_buyer_a", records)
    _write(vendor_a_cl, addr, "commit_bid", [1, h1], "t1_commit_h1", records)

    # Correction 2 Demo: Buyer A hits per-buyer active cap (4), 5th reverts, Buyer B is UNAFFECTED!
    _log("\n=== Correction 2: Per-Buyer Active Cap (No Global Exhaustion) Demo ===")
    for i in (2, 3, 4):
        _write(buyer_a_cl, addr, "open_tender", [f"BuyerA Active {i}", "Spec", 500, 60, 180], f"t{i}_open_by_buyer_a", records)
    _write(
        buyer_a_cl, addr, "open_tender", ["BuyerA Overflow 5", "Spec", 500, 60, 180],
        "guard_reject_buyer_a_5th_active", records, expected_failure=True
    )
    _write(
        buyer_b_cl, addr, "open_tender", ["BuyerB Unaffected Tender", "Spec", 500, 60, 180],
        "t5_open_by_buyer_b_unaffected", records
    )
    buyer_a_active = _read(buyer_a_cl, addr, "get_buyer_active_tender_count", [buyer_a.address])
    buyer_b_active = _read(buyer_b_cl, addr, "get_buyer_active_tender_count", [buyer_b.address])
    assert int(buyer_a_active) == 4 and int(buyer_b_active) == 1
    _log(f"  ACTIVE COUNTS VERIFIED: buyer_a={buyer_a_active}, buyer_b={buyer_b_active}")

    # Wait until Tender 1 commit_deadline passes, then prove shifted-pipe reveal fails COMMITMENT_MISMATCH
    t1_data = json.loads(_read(buyer_a_cl, addr, "get_tender", [1]))
    wait_sec = max(0, int(t1_data["commit_deadline"]) - int(time.time()) + 5)
    if wait_sec > 0:
        _log(f"  Waiting {wait_sec}s for Tender 1 reveal window...")
        time.sleep(wait_sec)
    _write(
        vendor_a_cl, addr, "reveal_and_evaluate", [1, 210, e1_url, "HSM", "FIPS140-3|salt1"],
        "t1_guard_reject_shifted_pipe_reveal", records, expected_failure=True
    )

    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "repo_url": repo_url,
        "deployed_commit_sha": commit_sha,
        "contract_address": addr,
        "code_parity": {
            "file": "contracts/sealed_bid_procurement.py",
            "address": addr,
            "bytes": len(onchain_bytes),
            "onchain_sha256": code_sha,
            "exact_match": True,
        },
        "correction_1_unambiguous_commitment": {
            "summary_1": "HSM|FIPS140-3",
            "salt_1": "salt1",
            "hash_1": h1,
            "summary_2": "HSM",
            "salt_2": "FIPS140-3|salt1",
            "hash_2": h2,
            "hashes_distinct": h1 != h2,
        },
        "correction_2_per_buyer_active_cap": {
            "buyer_a_active_count": int(buyer_a_active),
            "buyer_b_active_count": int(buyer_b_active),
            "total_tenders_opened": int(_read(buyer_a_cl, addr, "get_tender_count", [])),
        },
        "total_transactions": len(records),
        "transactions": records,
    }
    out = pathlib.Path("deploy/manifest.json")
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    _log(f"\nALL SEALED-BID-PROCUREMENT V2 PROOFS PASSED ({len(records)} finalized txs). Saved to {out}")


if __name__ == "__main__":
    main()
