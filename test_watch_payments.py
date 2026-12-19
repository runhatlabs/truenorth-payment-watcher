from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import json
import sys
import os
import tempfile

from watch_payments import CoreError, incoming, report_changes, rpc, watch


def payment(address="watched", output=0, amount="0.00000001", depth=0, category="receive"):
    return dict(address=address, txid="tx", vout=output, amount=Decimal(amount),
                confirmations=depth, category=category)


class WatcherTests(unittest.TestCase):
    def test_exact_sum_excludes_unwatched_and_outgoing_outputs(self):
        rows = [payment(), payment(output=1, amount="1.00000009"), payment(),
                payment(address="other"), payment(output=2, category="send"),
                payment(output=3, category="immature")]
        self.assertEqual(incoming(rows, {"watched"}),
                         {("watched", "tx"): (Decimal("1.00000010"), 0)})

    def test_threshold_progression_and_reorg(self):
        views = [incoming([payment(depth=depth)], {"watched"}) for depth in (0, 1, 2, 2, 1, 2, -1)]
        with redirect_stdout(StringIO()) as output:
            previous = {}
            for view in views + [{}]:
                report_changes(previous, view, 2, "tNORTH")
                previous = view
        lines = output.getvalue().splitlines()
        self.assertEqual([line.split(":")[0] for line in lines], [
            "seen", "updated", "target reached (2)", "below target again",
            "target reached (2)", "conflicted", "no longer listed",
        ])
        self.assertIn("amount=0.00000001 tNORTH confirmations=2", lines[2])

    def test_wallet_rpc_arguments_and_history_anchor(self):
        args = SimpleNamespace(network="testnet4", wallet="test", address=["input"], cli="core-cli",
                               datadir="data folder", cli_arg=["-rpcport=19554"], from_height=20, confirmations=2,
                               once=True, state=None, json=False, exec=None)
        chain = dict(chain="testnet4", initialblockdownload=False, blocks=30, bestblockhash="tip")
        calls = [chain, dict(ismine=False, iswatchonly=True, address="watched"), "block19",
                 dict(transactions=[payment(depth=2)], lastblock="block23")]
        with patch("watch_payments.rpc", side_effect=calls) as core, \
             redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            watch(args)
        self.assertEqual(core.call_args_list[2].args[1:], ("getblockhash", 19))
        self.assertEqual(core.call_args.args, (
            ["core-cli", "-rpcwallet=test", "-testnet4", "-datadir=data folder", "-rpcport=19554"],
            "listsinceblock", "block19", 8,
        ))
        self.assertIn("target reached (2)", output.getvalue())

    def test_cli_json_preserves_precision_and_reports_invalid_output(self):
        with patch("watch_payments.subprocess.run") as run:
            run.return_value.stdout = '{"amount": 0.00000001}'
            amount = rpc(["core-cli"], "listsinceblock")["amount"]
            self.assertIsInstance(amount, Decimal)
            self.assertEqual(amount, Decimal("0.00000001"))
            run.return_value.stdout = "invalid"
            with self.assertRaisesRegex(CoreError, "Invalid JSON"):
                rpc(["core-cli"], "listsinceblock")


    def run_watch(self, polls, **kwargs):
        """One watch(--once) run against a node that answers `polls` for listsinceblock; returns its output."""
        settings = dict(network="testnet4", wallet="shop", address=["watched"], cli="core-cli", datadir=None,
                        cli_arg=[], from_height=None, confirmations=2, once=True, state=None, json=False, exec=None)
        args = SimpleNamespace(**{**settings, **kwargs})
        chain = dict(chain="testnet4", initialblockdownload=False, blocks=30, bestblockhash="tip")
        calls = [chain, dict(ismine=True, address="watched")] + polls
        with patch("watch_payments.rpc", side_effect=calls) as core, \
             redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            watch(args)
        self.last_call = core.call_args.args
        return output.getvalue()

    def test_state_file_resumes_without_repeating(self):
        with tempfile.TemporaryDirectory() as folder:
            state = os.path.join(folder, "watch.json")
            first = self.run_watch([dict(transactions=[payment(depth=1)], lastblock="b29")], state=state)
            self.assertIn("seen:", first)
            # the next run starts at the saved anchor and reports only the change
            again = self.run_watch([dict(transactions=[payment(depth=1)], lastblock="b29")], state=state)
            self.assertEqual(again, "")
            self.assertEqual(self.last_call[1:], ("listsinceblock", "b29", 8))
            later = self.run_watch([dict(transactions=[payment(depth=2)], lastblock="b30")], state=state)
            self.assertIn("target reached (2)", later)
            with open(state) as f:
                self.assertEqual(json.load(f)["anchor"], "b30")

    def test_state_file_for_other_settings_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            state = os.path.join(folder, "watch.json")
            self.run_watch([dict(transactions=[], lastblock="b29")], state=state)
            args = SimpleNamespace(network="testnet4", wallet="shop", address=["watched"], cli="core-cli", datadir=None,
                                   cli_arg=[], from_height=None, confirmations=6, once=True, state=state, json=False, exec=None)
            chain = dict(chain="testnet4", initialblockdownload=False, blocks=30, bestblockhash="tip")
            with patch("watch_payments.rpc", side_effect=[chain, dict(ismine=True, address="watched")]), \
                 redirect_stderr(StringIO()), self.assertRaisesRegex(CoreError, "another network, wallet"):
                watch(args)

    def test_payments_age_out_quietly_but_removed_ones_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            state = os.path.join(folder, "watch.json")
            self.run_watch([dict(transactions=[payment(output=0, depth=2), payment(output=1, address="watched", depth=1)],
                                 lastblock="b30")], state=state)
            # past the target and out of the window: nothing to say; taken back in a reorg: reported
            out = self.run_watch([dict(transactions=[], removed=[payment(output=1, depth=1)], lastblock="b31")], state=state)
            self.assertEqual(out.splitlines(), ["no longer listed: txid=tx address=watched"])


    def test_json_lines_keep_exact_amounts(self):
        out = self.run_watch([dict(transactions=[payment(amount="1.00000009", depth=2)], lastblock="b30")], json=True)
        event = json.loads(out)
        self.assertEqual(event, {"event": "target_reached", "txid": "tx", "address": "watched", "amount": "1.00000009",
                                 "unit": "tNORTH", "confirmations": 2, "target": 2})


    def test_exec_runs_once_at_the_target_with_the_payment_in_its_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            log = os.path.join(folder, "paid.txt")
            hook = f"{sys.executable} -c \"import os; open({log!r}, 'a').write(os.environ['TN_TXID'] + ' ' + os.environ['TN_AMOUNT'] + ' ' + os.environ['TN_CONFIRMATIONS'] + chr(10))\""
            self.run_watch([dict(transactions=[payment(depth=1)], lastblock="b29")], exec=hook)
            self.assertFalse(os.path.exists(log))           # below the target: not yet
            self.run_watch([dict(transactions=[payment(amount="0.5", depth=2)], lastblock="b30")], exec=hook)
            with open(log) as f:
                self.assertEqual(f.read(), "tx 0.50000000 2\n")

    def test_failing_exec_does_not_stop_the_watcher(self):
        out = self.run_watch([dict(transactions=[payment(depth=2)], lastblock="b30")], exec=f"{sys.executable} -c \"raise SystemExit(3)\"")
        self.assertIn("target reached (2)", out)


if __name__ == "__main__":
    unittest.main()
