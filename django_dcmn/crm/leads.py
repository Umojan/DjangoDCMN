"""The lead plan of a saved quote (`quotes.plan`), read together with its ServiceLinks."""

from collections.abc import Mapping

from quotes import plan
from quotes.models import QuoteSubmission

from .models import ServiceLink


def current_links(source_key: str) -> dict[str, ServiceLink]:
    """The latest link (highest seq) per service of a source. A move that made no card changed nothing, so it does not
    count: the service is what it was before."""
    links: dict[str, ServiceLink] = {}
    for link in ServiceLink.objects.filter(source_key=source_key).order_by('service_key', 'seq'):
        if not plan.is_failed_move(link):
            links[link.service_key] = link
    return links


def quote_plan(quote: QuoteSubmission, links: Mapping[str, ServiceLink] | None = None) -> plan.LeadPlan:
    """The leads this quote should have, given what was already created, dismissed or moved."""
    return plan.quote_plan(quote.lines.all(), current_links(f'qr:{quote.pk}') if links is None else links)
