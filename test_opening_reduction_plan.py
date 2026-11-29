import unittest

from opening_reduction_plan import build_plan


class OpeningReductionPlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = dict(codes=['588170', '159971'], target_pct=60)
        self.config = dict(cash=59.90, frozen_cash=0, positions=[
            dict(code='588170', name='科创半导', quantity=30_100),
            dict(code='159971', name='创业100', quantity=27_800),
            dict(code='002384', name='东山精密', quantity=100),
        ])
        self.quotes = {
            '588170': dict(price=.631, previous_close=.686),
            '159971': dict(price=.765, previous_close=.798),
            '002384': dict(price=69.80, previous_close=72.70),
        }

    def test_near_target_uses_full_account_and_ranks_larger_exposure(self):
        result = build_plan(self.plan, self.config, self.quotes,
                            {'588170': 30_100, '159971': 27_800})
        self.assertEqual(result['equity'], 47_300)
        self.assertTrue(result['target_reached'])
        self.assertGreater(result['after_pct'], 59.8)
        self.assertLessEqual(result['after_pct'], 60)
        self.assertEqual([leg['code'] for leg in result['legs']], ['159971', '588170'])
        self.assertEqual([leg['quantity'] for leg in result['legs']], [13_000, 14_200])

    def test_confirmed_zero_and_odd_partial_produce_explicit_shortfall(self):
        result = build_plan(self.plan, self.config, self.quotes,
                            {'588170': 10_055, '159971': 0})
        self.assertFalse(result['target_reached'])
        self.assertGreater(result['after_pct'], 60)
        self.assertEqual([(leg['code'], leg['quantity'], leg['available']) for leg in result['legs']],
                         [('588170', 10_000, 10_055), ('159971', 0, 0)])

    def test_missing_sellability_and_incomplete_account_are_rejected(self):
        with self.assertRaisesRegex(ValueError, '159971券商可卖量'):
            build_plan(self.plan, self.config, self.quotes, {'588170': 30_100})
        self.quotes.pop('002384')
        with self.assertRaisesRegex(ValueError, '002384盘中价格'):
            build_plan(self.plan, self.config, self.quotes, {'588170': 30_100, '159971': 27_800})

    def test_at_target_returns_no_orders_and_tie_prefers_weaker_quote(self):
        self.config.update(cash=1000, positions=[
            dict(code='588170', name='科创半导', quantity=1_000),
            dict(code='159971', name='创业100', quantity=1_000),
        ])
        self.quotes['588170'] = dict(price=1, previous_close=1.25)
        self.quotes['159971'] = dict(price=1, previous_close=1.10)
        availability = {'588170': 1_000, '159971': 1_000}
        result = build_plan(self.plan, self.config, self.quotes, availability)
        self.assertEqual(result['legs'][0]['code'], '588170')
        self.assertTrue(result['target_reached'])
        self.assertEqual(result['after_pct'], 60)
        self.assertGreater(result['legs'][0]['quantity'], 0)
        self.quotes['588170'].pop('previous_close')
        result = build_plan(self.plan, self.config, self.quotes, availability)
        self.assertEqual(result['legs'][0]['code'], '159971')
        self.assertIsNone(result['legs'][1]['daily_change_pct'])
        self.config['cash'] = 10_000
        result = build_plan(self.plan, self.config, self.quotes, availability)
        self.assertTrue(result['target_reached'])
        self.assertEqual([leg['quantity'] for leg in result['legs']], [0, 0])

    def test_optional_fee_model_reports_post_fee_exposure(self):
        result = build_plan(
            self.plan, self.config, self.quotes,
            {'588170': 30_100, '159971': 27_800},
            fee_model={'etf': {'commission_per_10k': 1.0, 'minimum_commission': 5.0}},
        )
        self.assertEqual(result['estimated_fees'], 10.0)
        self.assertGreater(result['after_pct_net'], result['after_pct'])


if __name__ == '__main__':
    unittest.main()
