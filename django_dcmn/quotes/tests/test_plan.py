"""The lead rules of the sales team (quotes/plan.py), as pure functions."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from quotes.plan import carriers, lead_plan, quote_plan


def link(service: str, state: str = 'created', pk: int = 1, moved_to: str = '', record: str = '7'):
    return SimpleNamespace(service_key=service, state=state, pk=pk, target_record_id=record if state != 'failed' else '',
                           overrides={'moved_to': moved_to} if state == 'moved' else {})


def lines(*services):
    return [SimpleNamespace(service_key=key, position=n, is_primary=n == 1,
                            implied_services=['apostille'] if key == 'fbi' else [])
            for n, key in enumerate(services, start=1)]


class LeadPlanTests(SimpleTestCase):
    def test_rules(self):
        cases = {
            ('apostille',): ('apostille',), ('translation', 'apostille'): ('apostille',),
            ('fingerprinting', 'apostille'): ('apostille',), ('fbi',): ('apostille',),
            ('fbi', 'mobile-notary', 'translation'): ('apostille',), ('embassy', 'apostille', 'fbi'): ('embassy',),
            ('translation', 'embassy'): ('embassy',), ('mobile-notary', 'translation'): ('mobile-notary', 'translation'),
            ('fingerprinting',): ('fingerprinting',), ('other', 'retrieval'): (), ('other', 'i9'): ('i9',), (): (),
        }
        for services, leads in cases.items():
            with self.subTest(services=services):
                plan = lead_plan(services)
                self.assertEqual(plan.leads, leads)
                self.assertEqual(set(plan.carried), set(services) - set(leads) - {'other', 'retrieval'})

    def test_existing_leads_are_kept(self):
        """Quotes from before the rules have a lead per service."""
        plan = quote_plan(lines('apostille', 'fbi', 'translation'), {
            'apostille': link('apostille'), 'fbi': link('fbi', pk=2), 'translation': link('translation', pk=3)})
        self.assertEqual((plan.leads, plan.carried), (('apostille', 'fbi', 'translation'), {}))

    def test_an_fbi_link_without_a_record_is_an_apostille_lead(self):
        for state in ('failed', 'retry', 'degraded'):
            with self.subTest(state=state):
                asked, links = lines('fbi', 'translation'), {'fbi': link('fbi', state, record='')}
                self.assertEqual(quote_plan(asked, links).leads, ('apostille',))
                self.assertEqual(carriers(asked, links), {'fbi': ('apostille', None), 'translation': ('apostille', None)})

    def test_an_fbi_link_that_waits_for_a_decision_is_kept(self):
        plan = quote_plan(lines('fbi', 'translation'), {'fbi': link('fbi', 'needs_decision', record='')})
        self.assertEqual(plan.leads, ('fbi', 'translation'))

    def test_an_embassy_request_gets_its_lead_next_to_an_older_apostille_one(self):
        plan = quote_plan(lines('apostille', 'embassy', 'translation'), {'apostille': link('apostille')})
        self.assertEqual((plan.leads, plan.carried), (('embassy', 'apostille'), {'translation': 'embassy'}))

    def test_an_embassy_lead_added_later_does_not_take_over(self):
        links = {'apostille': link('apostille'), 'embassy': link('embassy', pk=2)}
        self.assertEqual(quote_plan(lines('apostille', 'translation', 'embassy'), links).carried,
                         {'translation': 'apostille'})

    def test_a_moved_lead_takes_the_others_along(self):
        for target in ('embassy', 'mobile-notary', 'fbi'):
            with self.subTest(target=target):
                links = {'apostille': link('apostille', 'moved', moved_to=target), target: link(target, pk=2)}
                asked = lines('apostille', 'translation', 'fingerprinting')
                self.assertEqual(quote_plan(asked, links).leads, () if target != 'embassy' else ('embassy',))
                self.assertEqual({key: lead for key, (lead, _) in carriers(asked, links).items()},
                                 dict.fromkeys(('apostille', 'translation', 'fingerprinting'), target))

    def test_a_moved_embassy_lead_takes_its_apostille_along(self):
        for other in ('apostille', 'fbi'):
            for target in ('triple-seal', 'mobile-notary', ''):
                with self.subTest(other=other, target=target):
                    links = {'embassy': link('embassy', 'moved', moved_to=target)}
                    if target:
                        links[target] = link(target, pk=2)
                    asked = lines('embassy', other, 'translation')
                    self.assertEqual(quote_plan(asked, links).leads, ())
                    self.assertEqual({key: lead for key, (lead, _) in carriers(asked, links).items()},
                                     dict.fromkeys(('embassy', other, 'translation'), target or 'embassy'))

    def test_an_embassy_request_is_not_carried_by_a_moved_apostille_lead(self):
        links = {'apostille': link('apostille', 'moved', moved_to='mobile-notary'), 'mobile-notary': link('mobile-notary', pk=2)}
        self.assertEqual(quote_plan(lines('apostille', 'embassy'), links).leads, ('embassy',))

    def test_a_lead_moved_out_of_the_quote_asks_for_nothing_more(self):
        links = {'apostille': link('apostille', 'moved')}
        self.assertEqual(quote_plan(lines('apostille', 'translation'), links).leads, ())
        self.assertEqual(carriers(lines('apostille', 'translation'), links)['translation'][1].state, 'moved')

    def test_after_a_dismissed_apostille_the_other_services_get_their_leads(self):
        links = {'apostille': link('apostille', 'dismissed')}
        self.assertEqual(quote_plan(lines('apostille', 'translation'), links).leads, ('translation',))
        self.assertEqual(quote_plan(lines('fbi'), links).leads, ())
