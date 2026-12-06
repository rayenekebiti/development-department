import unittest

from shop.orders import Order


class OrderTest(unittest.TestCase):
    def test_total_is_the_subtotal(self):
        self.assertEqual(Order(1250).total_cents(), 1250)

    def test_negative_subtotal_is_rejected(self):
        with self.assertRaises(ValueError):
            Order(-1)


if __name__ == "__main__":
    unittest.main()
