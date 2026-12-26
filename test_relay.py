import tempfile
import unittest
from pathlib import Path
from relay import RelayDB, is_entry, is_breakeven

class ClassifierTests(unittest.TestCase):
    def test_sureshot_examples(self):
        for signal in [
            "EURAUD SELL 1.6436\nSL: 1.6486\nTP: 1.6336\n–Trade by David",
            "GBPCAD BUY 1.8338\nSL: 1.8288\nTP: 1.8438\n–Trade by Flynn",
            "EURAUD BUY LIMIT 1.6380\nSL: 1.633\nTP: 1.648\n–Trade by Flynn",
            "GOLD BUY 2645.50\nSL: 2640\nTP1: 2650\nTP2: 2655",
            "USDJPY SELL LIMIT 156.20\nSL: 156.70\nTP: 155.7",
        ]:
            self.assertTrue(is_entry(signal), signal)
    def test_ignore_comments_and_invalid(self):
        for signal in [
            "EURAUD FULL TP HIT!\n100+ PIPS SECURED!",
            "Partial close 50%", "Move SL to entry",
            "EURAUD BUY 1.6380\nSL: 1.6390",
            "EURAUD SELL 1.6380\nTP: 1.6300",
            "EURAUD SELL 1.6380\nSL: 1.6500\nTP: 1.6300\nFULL TP HIT!",
            "EURAUD BUY STOP 1.6380\nSL: 1.6300",
        ]:
            self.assertFalse(is_entry(signal), signal)
    def test_be(self):
        for text in ["Move SL to entry", "TP1 hit! Move your stop loss to break even.", "SL to BE"]:
            self.assertTrue(is_breakeven(text), text)
        for text in ["TP HIT", "SL hit", "Do not move SL to entry", "Partial close"]:
            self.assertFalse(is_breakeven(text), text)
    def test_persistent_dedup_and_exact_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)/"relay.sqlite"
            db = RelayDB(p)
            self.assertTrue(db.reserve(-1001, 1, -1009, "entry"))
            self.assertFalse(db.reserve(-1001, 1, -1009, "entry"))
            random_id = db.random_id(-1001, 1, -1009)
            db.close()
            db = RelayDB(p)
            self.assertEqual(db.random_id(-1001, 1, -1009), random_id)
            self.assertEqual(db.status(-1001,1,-1009),"pending")
            db.finish(-1001,1,-1009,"sent",100)
            self.assertEqual(db.original(-1001,1,-1009),100)
            self.assertIsNone(db.original(-1002,1,-1009))
            self.assertTrue(db.reserve(-1002,1,-1009,"entry"))
            db.advance(-1001,-1009,99)
            db.advance(-1001,-1009,12)
            self.assertEqual(db.cursor(-1001,-1009),99)
            db.close()

if __name__ == "__main__":
    unittest.main()
