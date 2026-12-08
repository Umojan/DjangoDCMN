"""Integer cents: parsing, formatting, rounding, the Zoho edge."""

import random
from decimal import ROUND_HALF_EVEN, Decimal

from billing.money import fmt, half_even, parse_dollars, zoho_number
from crm.testing import NoNetworkTestCase


class MoneyTests(NoNetworkTestCase):
    def test_parse_dollars(self):
        for text, cents in (('1,045.00', 104500), ('1045', 104500), ('0.01', 1), ('0', 0), ('12.5', 1250),
                            (' 7.05 ', 705), ('1,234,567.89', 123456789), ('999999999.99', 99999999999)):
            with self.subTest(text=text):
                self.assertEqual(parse_dollars(text), cents)

    def test_parse_dollars_refuses_everything_else(self):
        for text in ('', ' ', '-1', '+1', '1.234', '1.', '.5', '1,04', '10,45.00', '1,0450', ',100', '1 000', '$5',
                     'ten', '1e3', '1.2.3', '٣', '1,045,0', '1_000', 'nan', '9999999999', None, 5, 5.0):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_dollars(text)

    def test_fmt(self):
        for cents, text in ((0, '$0.00'), (1, '$0.01'), (104500, '$1,045.00'), (123456789, '$1,234,567.89'),
                            (-52250, '-$522.50')):
            self.assertEqual(fmt(cents), text)

    def test_parse_reads_what_fmt_writes(self):
        for _ in range(500):
            cents = random.randrange(0, 10**9)
            self.assertEqual(parse_dollars(fmt(cents).removeprefix('$')), cents)

    def test_zoho_number(self):
        for cents, number in ((52250, 522.5), (1, 0.01), (0, 0.0), (104501, 1045.01)):
            self.assertEqual(zoho_number(cents), number)
            self.assertIsInstance(zoho_number(cents), float)
        for _ in range(500):
            cents = random.randrange(0, 10**9)
            self.assertEqual(round(zoho_number(cents) * 100), cents)

    def test_half_even(self):
        for n, d, result in ((5, 10, 0), (15, 10, 2), (25, 10, 2), (35, 10, 4), (26, 10, 3), (24, 10, 2), (0, 7, 0),
                             (-15, 10, -2), (-5, 10, 0)):
            self.assertEqual(half_even(n, d), result, (n, d))
        for _ in range(1000):
            n, d = random.randrange(0, 10**9), random.choice((2, 3, 7, 100, 10000))
            self.assertEqual(half_even(n, d), int((Decimal(n) / d).quantize(Decimal(1), ROUND_HALF_EVEN)), (n, d))
