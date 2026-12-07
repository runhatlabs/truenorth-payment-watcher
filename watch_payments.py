#!/usr/bin/env python3
"""Report incoming TrueNorth payments through a wallet's local Core RPC."""

import argparse
from collections import defaultdict
from decimal import Decimal
import json
import math
import subprocess
import sys
import time


class CoreError(Exception):
    """The node or CLI could not answer a request."""


def rpc(command, *args):
    # The CLI handles local RPC cookie authentication and wallet selection.
    try:
        result = subprocess.run(
            [*command, *map(str, args)], capture_output=True, text=True,
            check=True, timeout=30,
        )
    except subprocess.CalledProcessError as error:
        raise CoreError(error.stderr.strip() or f"CLI exited with {error.returncode}") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CoreError(str(error)) from error

    # getblockhash returns plain text. Wallet and chain-info calls return JSON.
    if args[0] == "getblockhash":
        return result.stdout.strip()
    try:
        return json.loads(result.stdout, parse_float=Decimal)
    except ValueError as error:
        raise CoreError(f"Invalid JSON from {args[0]}") from error


def incoming(rows, addresses):
    """Combine outputs paying the same address in the same transaction."""
    totals = defaultdict(Decimal)
    depths = {}
    seen_outputs = set()
    for row in rows:
        address = row.get("address")
        if row["category"] != "receive" or address not in addresses:
            continue
        key = (address, row["txid"])
        output = (key, row["vout"])
        if output in seen_outputs:
            continue
        seen_outputs.add(output)
        totals[key] += row["amount"]
        depths[key] = row["confirmations"]
    return {key: (amount, depths[key]) for key, amount in totals.items()}


def report_changes(previous, current, target, unit):
    for key, (amount, depth) in current.items():
        if previous.get(key) == (amount, depth):
            continue
        old_depth = previous.get(key, (0, -1))[1]
        if depth < 0:
            status = "conflicted"
        elif depth >= target > old_depth:
            status = f"target reached ({target})"
        elif old_depth >= target > depth:
            status = "below target again"
        else:
            status = "seen" if key not in previous else "updated"
        address, txid = key
        print(f"{status}: txid={txid} address={address} amount={amount:.8f} {unit} "
              f"confirmations={depth}", flush=True)

    # A payment can disappear from this view, for example after a chain reorg.
    for address, txid in previous.keys() - current.keys():
        print(f"no longer listed: txid={txid} address={address}", flush=True)


def watch(args):
    command = [args.cli, f"-rpcwallet={args.wallet}"]
    if args.network != "mainnet":
        command.append(f"-{args.network}")
    if args.datadir:
        command.append(f"-datadir={args.datadir}")

    chain = rpc(command, "getblockchaininfo")
    if chain["initialblockdownload"]:
        raise CoreError("The node is still syncing. Try again when it has caught up.")
    if chain["chain"] != ("main" if args.network == "mainnet" else args.network):
        raise CoreError(f"Connected to the wrong chain: {chain['chain']}")

    addresses = set()
    for address in args.address:
        info = rpc(command, "getaddressinfo", address)
        if not (info["ismine"] or info.get("iswatchonly")):
            raise CoreError(f"Address is not tracked by wallet {args.wallet}: {address}")
        addresses.add(info["address"])

    # Use a fixed anchor so a payment remains visible as confirmations change.
    # Without a backfill height, include pending payments and new blocks only.
    height = args.from_height
    if height is not None and height > chain["blocks"]:
        raise CoreError(f"Start height {height} is above the chain tip {chain['blocks']}")
    anchor = None if height == 0 else (
        chain["bestblockhash"] if height is None else rpc(command, "getblockhash", height - 1)
    )
    query = () if anchor is None else (anchor,)
    unit = "NORTH" if args.network == "mainnet" else "tNORTH"
    previous = {}
    print(f"Watching {len(addresses)} address(es) on {args.network}, "
          f"target={args.confirmations}", file=sys.stderr, flush=True)
    while True:
        try:
            rows = rpc(command, "listsinceblock", *query)["transactions"]
            current = incoming(rows, addresses)
        except CoreError as error:
            if args.once:
                raise
            print(f"Poll failed, will retry: {error}", file=sys.stderr, flush=True)
        else:
            report_changes(previous, current, args.confirmations, unit)
            previous = current
        if args.once:
            return
        time.sleep(args.interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", choices=("testnet4", "mainnet", "regtest"), default="testnet4")
    parser.add_argument("--wallet", required=True, help="loaded Core wallet with the target addresses")
    parser.add_argument("--address", action="append", required=True, help="repeat to watch multiple addresses")
    parser.add_argument("--confirmations", type=int, default=6, help="target confirmation count (default: 6)")
    parser.add_argument("--interval", type=float, default=10, help="seconds between polls (default: 10)")
    parser.add_argument("--from-height", type=int, help="include wallet history from this block height")
    parser.add_argument("--cli", default="truenorth-cli", help="path to truenorth-cli if outside PATH")
    parser.add_argument("--datadir", help="Core data directory if outside the default location")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    args = parser.parse_args()
    if args.confirmations < 1:
        parser.error("--confirmations must be at least 1")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a positive, finite number")
    if args.from_height is not None and args.from_height < 0:
        parser.error("--from-height must be non-negative")
    try:
        watch(args)
    except KeyboardInterrupt:
        return 130
    except CoreError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
