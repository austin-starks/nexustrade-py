import unittest

from nexustrade.portfolio import crypto_asset


class CryptoAssetTests(unittest.TestCase):
    def test_a_coin_is_priced_in_dollars_and_a_pair_keeps_its_quote(self):
        for written, symbol in [
            ("ETH", "ETH-USD"),
            ("eth-usd", "ETH-USD"),
            ("AAVE-USDT", "AAVE-USDT"),
            ("aave/usdc", "AAVE-USDC"),
        ]:
            with self.subTest(written=written):
                self.assertEqual(crypto_asset(written)["symbol"], symbol)
                self.assertEqual(crypto_asset(written)["name"], symbol)
