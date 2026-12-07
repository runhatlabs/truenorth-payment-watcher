# TrueNorth payment watcher

Watch one or more receive addresses in a local TrueNorth Core wallet. The script prints the transaction ID, address, amount and confirmation count. It reports when a payment reaches the confirmation target and when a chain reorganization drops a previously observed payment below it. It adds multiple outputs to the same address within one transaction and uses decimal amounts to preserve all eight places.

Requires Python 3.9 or later, with only the standard library, and a running, synced [TrueNorth Core](https://github.com/truenorth-project/truenorth/releases) node. Put `truenorth-cli` on your `PATH` or supply `--cli` with its full path. The CLI uses Core's local RPC cookie. Keep RPC local and run the watcher as the same OS user as the node. If the node uses a custom data directory, pass `--datadir` to the watcher and `-datadir=...` to the setup commands.

## Try it on testnet4

Start a testnet4 node in one terminal and check sync from a second terminal. Wait until `initialblockdownload` is `false` and `blocks` matches `headers`.

```powershell
truenorthd -testnet4
```

```powershell
truenorth-cli -testnet4 getblockchaininfo
truenorth-cli -testnet4 createwallet tn-demo
$receive = truenorth-cli -testnet4 -rpcwallet=tn-demo getnewaddress
python watch_payments.py --network testnet4 --wallet tn-demo --address $receive --confirmations 2
```

If the wallet already exists, use `truenorth-cli -testnet4 loadwallet tn-demo` when it is unloaded. Copy the `tnorth41.` receiving address and request test coins from the [testnet4 faucet](https://www.tncoin.xyz/faucet/testnet/). Leave the watcher running and look for the transaction and `target reached (2)`. The first poll that sees a payment may already have one or more confirmations. Repeat `--address ADDRESS` on the same command line to watch other addresses in the wallet.

## Run it on mainnet

Start Core with its mainnet wallet, then use an existing receiving address, or generate one as below. Replace `shop` with the name of your loaded mainnet wallet.

```powershell
$receive = truenorth-cli -rpcwallet=shop getnewaddress
python watch_payments.py --network mainnet --wallet shop --address $receive --confirmations 6
```

You can keep spending keys elsewhere. For an address created outside Core, import its public `addr(...)` descriptor into a dedicated Core wallet with private keys disabled. Get the descriptor checksum with `getdescriptorinfo`. The PowerShell example uses `-stdin` to pass the JSON without shell quote conversion. Use `-testnet4` on all CLI calls and a testnet4 address when trying this on testnet4.

```powershell
$receive = 'REPLACE_WITH_YOUR_PUBLIC_NORTH_ADDRESS'
truenorth-cli -named createwallet wallet_name=shop-watch disable_private_keys=true
$descriptor = (truenorth-cli getdescriptorinfo "addr($receive)" | ConvertFrom-Json).descriptor
ConvertTo-Json -Compress -InputObject @(@{desc=$descriptor; timestamp='now'}) |
    truenorth-cli -rpcwallet=shop-watch -stdin importdescriptors
python watch_payments.py --network mainnet --wallet shop-watch --address $receive
```

Check that the import returns `success: true` before sharing the address with customers. `timestamp='now'` is for new addresses. For older payments, use an earlier Unix timestamp in the descriptor import and ensure the node has the corresponding block data for the rescan.

## Bash quick start

For Linux or macOS, run `truenorthd -testnet4` in one terminal, then use Bash in the second.

```bash
truenorth-cli -testnet4 getblockchaininfo
truenorth-cli -testnet4 createwallet tn-demo
receive=$(truenorth-cli -testnet4 -rpcwallet=tn-demo getnewaddress)
python3 watch_payments.py --network testnet4 --wallet tn-demo --address "$receive" --confirmations 2
```

For mainnet, start `truenorthd` with the loaded wallet named `shop`, then run:

```bash
receive=$(truenorth-cli -rpcwallet=shop getnewaddress)
python3 watch_payments.py --network mainnet --wallet shop --address "$receive" --confirmations 6
```

## Polling and restart behavior

- Start the watcher before requesting payment. By default, it includes unconfirmed wallet entries and payments confirmed after the starting tip. Use `--from-height HEIGHT` to replay confirmed history from a specific block. Add `--once` for one poll, or `--interval 15` to change the polling interval.
- The example keeps its last view in memory and polls a fixed block anchor. Long runs or older backfills increase the amount of wallet history scanned per poll. Restarts can repeat messages if history is replayed.
- A zero-confirmation entry is a wallet observation. A wallet can retain it after it leaves the mempool. A payment with negative confirmations conflicts with another transaction. Mining rewards are excluded. Use a fresh receive address per invoice and validate the expected amount and confirmation count before fulfillment. An application should persist invoice state and process repeats safely.

## Tests and references

Run the local tests with `python -m unittest -v`. They use simulated wallet RPC results. The testnet4 instructions above exercise the actual node and faucet.

- [TrueNorth Core testnet4 runbook](https://github.com/truenorth-project/truenorth/blob/master/doc/testnet.md)
- [Core `listsinceblock` RPC reference](https://bitcoincore.org/en/doc/30.0.0/rpc/wallet/listsinceblock/)
- [TrueNorth payment watcher bounty](https://www.tncoin.xyz/bounties/?id=f0f608ebd6bfdf62)
