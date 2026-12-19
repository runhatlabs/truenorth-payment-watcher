#!/usr/bin/env python3
"""Report incoming TrueNorth payments through a wallet's local Core RPC."""

import argparse
from collections import defaultdict
from decimal import Decimal
import json
import math
import os
import shlex
import subprocess
import sys
import time

# Blocks kept in view past the confirmation target. A payment that reached the
# target is re-read until it is this much deeper, so a reorganisation that
# takes its confirmations back below the target is still reported.
REORG_WINDOW = 6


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


def report_changes(previous, current, target, unit, as_json=False):
    """Print what changed since the last poll and return it as events."""
    events = []
    for key, (amount, depth) in current.items():
        if previous.get(key) == (amount, depth):
            continue
        old_depth = previous.get(key, (0, -1))[1]
        if depth < 0:
            event = "conflicted"
        elif depth >= target > old_depth:
            event = "target_reached"
        elif old_depth >= target > depth:
            event = "below_target"
        else:
            event = "seen" if key not in previous else "updated"
        address, txid = key
        events.append({"event": event, "txid": txid, "address": address,
                       "amount": f"{amount:.8f}", "unit": unit, "confirmations": depth, "target": target})

    # A payment can disappear from this view, for example after a chain reorg.
    for address, txid in previous.keys() - current.keys():
        events.append({"event": "dropped", "txid": txid, "address": address})

    for e in events:
        if as_json:
            # One JSON object per line, for other programs. Amounts are strings so no precision is lost.
            print(json.dumps(e), flush=True)
        elif e["event"] == "dropped":
            print(f"no longer listed: txid={e['txid']} address={e['address']}", flush=True)
        else:
            status = {"target_reached": f"target reached ({target})", "below_target": "below target again"}.get(e["event"], e["event"])
            print(f"{status}: txid={e['txid']} address={e['address']} amount={e['amount']} {unit} "
                  f"confirmations={e['confirmations']}", flush=True)
    return events


def run_hook(command, event, network):
    """Run the --exec command for a payment that reached its target. The command
    runs without a shell and gets the payment in environment variables, so no
    value from the chain ever becomes part of a command line. A failure is
    reported and the watcher carries on."""
    env = dict(os.environ, TN_EVENT=event["event"], TN_TXID=event["txid"], TN_ADDRESS=event["address"],
               TN_AMOUNT=event["amount"], TN_UNIT=event["unit"], TN_CONFIRMATIONS=str(event["confirmations"]),
               TN_NETWORK=network)
    try:
        subprocess.run(shlex.split(command, posix=os.name != "nt"), env=env, check=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"--exec failed for {event['txid']}: {error}", file=sys.stderr, flush=True)


def load_state(path, args, addresses):
    """(anchor, previous view) saved by an earlier run, or None without a state file."""
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    # A state file only fits the same wallet, network, addresses and target.
    if saved.get("version") != 1 or saved["watch"] != watched(args, addresses):
        raise CoreError(f"{path} was written for another network, wallet, address list or target. "
                        f"Use another --state file, or delete this one to start over.")
    previous = {(address, txid): (Decimal(amount), depth) for address, txid, amount, depth in saved["payments"]}
    return saved["anchor"], previous


def save_state(path, args, addresses, anchor, current):
    """Write the anchor and what has been reported, replacing the file in one step."""
    if not path:
        return
    payments = [[address, txid, str(amount), depth] for (address, txid), (amount, depth) in sorted(current.items())]
    temp = f"{path}.tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "watch": watched(args, addresses), "anchor": anchor, "payments": payments}, f, indent=1)
    os.replace(temp, path)


def watched(args, addresses):
    return {"network": args.network, "wallet": args.wallet, "addresses": sorted(addresses),
            "confirmations": args.confirmations}


def watch(args):
    command = [args.cli, f"-rpcwallet={args.wallet}"]
    if args.network != "mainnet":
        command.append(f"-{args.network}")
    if args.datadir:
        command.append(f"-datadir={args.datadir}")
    # Anything else the CLI needs to reach the node, such as -rpcport or -conf.
    command += args.cli_arg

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

    unit = "NORTH" if args.network == "mainnet" else "tNORTH"
    state = load_state(args.state, args, addresses)
    if state:
        # Carry on where the last run stopped: nothing already reported is repeated.
        anchor, previous = state
        print(f"Resuming from {args.state}", file=sys.stderr, flush=True)
    else:
        # Without a backfill height, include pending payments and new blocks only.
        height = args.from_height
        if height is not None and height > chain["blocks"]:
            raise CoreError(f"Start height {height} is above the chain tip {chain['blocks']}")
        anchor = "" if height == 0 else (
            chain["bestblockhash"] if height is None else rpc(command, "getblockhash", height - 1)
        )
        previous = {}
    # listsinceblock returns everything after the anchor, and as lastblock the
    # block this many confirmations deep. Moving the anchor to it each poll keeps
    # every payment below the target (plus REORG_WINDOW) in view while older
    # history is never read again, so a long run stays as fast as a short one.
    window = args.confirmations + REORG_WINDOW
    print(f"Watching {len(addresses)} address(es) on {args.network}, "
          f"target={args.confirmations}", file=sys.stderr, flush=True)
    while True:
        try:
            result = rpc(command, "listsinceblock", anchor, window)
            current = incoming(result["transactions"], addresses)
            # Payments the node took back in a reorganisation deeper than the anchor.
            removed = incoming(result.get("removed", []), addresses)
        except CoreError as error:
            if args.once:
                raise
            print(f"Poll failed, will retry: {error}", file=sys.stderr, flush=True)
        else:
            # A payment that passed the target and then left the window has aged
            # out, not disappeared: keep it out of the comparison.
            aged = {key: seen for key, seen in previous.items()
                    if key not in current and key not in removed and seen[1] >= args.confirmations}
            events = report_changes(previous, {**aged, **current}, args.confirmations, unit, args.json)
            if args.exec:
                for event in events:
                    if event["event"] == "target_reached":
                        run_hook(args.exec, event, args.network)
            previous, anchor = current, result["lastblock"]
            save_state(args.state, args, addresses, anchor, previous)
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
    parser.add_argument("--cli-arg", action="append", default=[], metavar="OPTION",
                        help="extra truenorth-cli option, such as -rpcport=19554; repeat for more")
    parser.add_argument("--state", help="file that keeps the watcher's place, so a restart repeats nothing")
    parser.add_argument("--json", action="store_true", help="print each change as one JSON object per line")
    parser.add_argument("--exec", metavar="COMMAND",
                        help="run COMMAND when a payment reaches the target; it gets TN_TXID, TN_ADDRESS, TN_AMOUNT, "
                             "TN_UNIT, TN_CONFIRMATIONS, TN_NETWORK and TN_EVENT in its environment")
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
