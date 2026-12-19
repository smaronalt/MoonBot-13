import unittest
from datetime import datetime, timezone
from unittest import mock

import bot


class MatchTests(unittest.TestCase):
    def test_matches(self):
        yes = [
            "KAYOU My Little Pony Moon 13 Booster Box",
            "MLP Moon-13 sealed box",
            "Kayou pony moon13 pack",
            "卡游 小马宝莉 辉月包 第13弹 整盒",
            "小马宝莉辉月13",
            "辉月包13弹",
            "卡遊 小馬寶莉 輝月包第13彈",
            "小马宝莉 辉月包 第十三弹",
            "小马宝莉 辉月包 第１３弹",  # full-width digits
        ]
        for t in yes:
            self.assertTrue(bot.match_moon13(t)[0], t)

    def test_rejects(self):
        no = [
            "Moon 13 lunar calendar poster",          # no pony/kayou context
            "KAYOU My Little Pony Moon 12 box",
            "卡游 小马宝莉 辉月包 第12弹",
            "卡游 小马宝莉 辉月包 第130弹",
            "KAYOU My Little Pony Crystal series",
            "Pokemon Moon 13",
        ]
        for t in no:
            self.assertFalse(bot.match_moon13(t)[0], t)

    def test_exact_flag(self):
        self.assertTrue(bot.match_moon13("KAYOU My Little Pony Moon 13")[1])
        self.assertFalse(bot.match_moon13("pony moon 13 cards")[1])


class HelperTests(unittest.TestCase):
    def test_domain(self):
        self.assertEqual(bot.registrable_domain("www.ebay.co.uk"), "ebay.co.uk")
        self.assertEqual(bot.domain_label("www.ebay.co.uk"), "ebay")
        self.assertEqual(bot.domain_label("item.taobao.com"), "taobao")

    def test_canonical(self):
        a = bot.canonical("https://Shop.com/p/1/?utm_source=x&id=5#frag")
        b = bot.canonical("https://shop.com/p/1?id=5&gclid=abc")
        self.assertEqual(a, b)

    def test_price(self):
        self.assertEqual(bot.extract_price("Moon 13 box $89.99 free ship"), (89.99, "USD"))
        self.assertEqual(bot.extract_price("辉月13 整盒 480元"), (480.0, "CNY"))
        self.assertEqual(bot.extract_price("no price here"), (None, None))

    def test_extract_results(self):
        data = {"organic": [{"link": "https://a.com/x", "title": "T", "description": "D"}],
                "shopping": [{"url": "https://b.com/y", "name": "N", "price": "$5"}]}
        r = bot.extract_results(data)
        self.assertEqual(len(r), 2)
        self.assertEqual(bot.extract_results("garbage"), [])


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        self.state = {"seen": {}, "prices": {}, "domains": {}}

    def item(self, url, title="KAYOU My Little Pony Moon 13 box $100", desc=""):
        ok, exact, how = bot.match_moon13(title, desc)
        return {"url": url, "title": title, "desc": desc, "exact": exact, "how": how, "price": ""}

    def test_marketplace_beats_new_domain(self):
        with mock.patch.object(bot, "domain_age_days", return_value=20):
            new = bot.score_listing(self.item("https://newshop.xyz/p"), self.state, self.now, [5])
        eb = bot.score_listing(self.item("https://www.ebay.com/itm/1"), self.state, self.now, [5])
        self.assertLess(new["trust"], 50)
        self.assertGreater(eb["trust"], 65)

    def test_price_far_below_median(self):
        self.state["prices"]["USD:box"] = [100.0] * 10
        it = self.item("https://www.ebay.com/itm/2", title="KAYOU MLP Moon 13 box $20")
        out = bot.score_listing(it, self.state, self.now, [5])
        self.assertTrue(any("far below" in r for r in out["reasons"]))

    def test_bad_words(self):
        it = self.item("https://www.ebay.com/itm/3", title="Custom proxy KAYOU MLP Moon 13 cards")
        out = bot.score_listing(it, self.state, self.now, [5])
        self.assertTrue(any("proxy/replica" in r for r in out["reasons"]))

    def test_embed_shape(self):
        it = bot.score_listing(self.item("https://www.ebay.com/itm/4"), self.state, self.now, [5])
        e = bot.build_embed(it)
        self.assertIn("fields", e)
        self.assertLessEqual(len(e["title"]), 250)


if __name__ == "__main__":
    unittest.main()
