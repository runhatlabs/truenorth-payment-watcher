from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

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
                               datadir="data folder", from_height=20, confirmations=2, once=True)
        chain = dict(chain="testnet4", initialblockdownload=False, blocks=30, bestblockhash="tip")
        calls = [chain, dict(ismine=False, iswatchonly=True, address="watched"), "block19",
                 dict(transactions=[payment(depth=2)])]
        with patch("watch_payments.rpc", side_effect=calls) as core, \
             redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            watch(args)
        self.assertEqual(core.call_args_list[2].args[1:], ("getblockhash", 19))
        self.assertEqual(core.call_args.args, (
            ["core-cli", "-rpcwallet=test", "-testnet4", "-datadir=data folder"],
            "listsinceblock", "block19",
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


if __name__ == "__main__":
    unittest.main()
