"""One definition for retail checkbox counts and selected offer IDs."""

from sqlalchemy import case, select

# Inclusive lower bounds. The greatest matching bound determines the range.
RETAIL_RANGES = (
    (0, "do-1000", "до 1000"),
    (1000, "1000-3000", "1000-3000"),
    (3000, "3000-5000", "3000-5000"),
    (5000, "5000-10000", "5000-10000"),
    (10000, "ot-10000", "от 10000"),
)


def retail_slug(prices):
    return case(*((prices.c.amount >= low, slug) for low, slug, _ in reversed(RETAIL_RANGES)))


def retail_filter(offers, prices, selected):
    slugs = [value for value in selected if isinstance(value, str)]
    return offers.c.id.in_(
        select(prices.c.offer_id)
        .where(prices.c.price_type == "retail", retail_slug(prices).in_(slugs))
        .correlate(None)
    )
