import re
from decimal import Decimal




EXCLUDED = {
    "product_id", "article_number", "manufacturer_article_number",
    "product_number", "supplier", "metadata", "source",
    "attribute_sources", "printed_page", "pdf_page",
    "gtin", "ean", "himiv", "sku", "artikelnummer", "art_nr", "ref",
}


def clean(value):
    if isinstance(value, dict):
        fields = {}

        for key, item in value.items():
            name = re.sub(
                r"[^\w]+", "_", key.casefold()
            ).strip("_")

            if name in EXCLUDED or name.startswith(
                ("source_", "pzn", "pharmazentralnummer")
            ):
                continue

            fields[key] = clean(item)

        return fields

    if isinstance(value, list):
        return [clean(item) for item in value]

    return value


def format_number(value):
    """Format a number without unnecessary trailing zeros."""

    number = Decimal(str(value))
    return format(number.normalize(), "f")


def is_measurement(value):
    """Check whether a dictionary is a structured measurement."""

    return (
        isinstance(value, dict)
        and set(value.keys()) == {"value", "unit"}
        and isinstance(value["value"], (int, float))
        and not isinstance(value["value"], bool)
        and isinstance(value["unit"], str)
        and bool(value["unit"].strip())
    )


def selected_attributes(product):
    attrs = product.get("normalized_attributes") or {}
    keys = product.get("most_important_features") or []
    if isinstance(keys, dict):
        return keys

    return {
        key: attrs[key]
        for key in keys
        if key in attrs
    }
