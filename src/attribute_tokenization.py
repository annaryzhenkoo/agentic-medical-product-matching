import re

from .product_representation import format_number, is_measurement





def _component(value):
    text = value.strip().casefold()
    if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", text):
        return format_number(text.replace(",", "."))
    # Keep operators, decimal points and ratios distinct.
    return re.sub(r"[\s_\-‐‑–]+", "_", text).strip("_")


def attribute_tokens(attributes):
    """Emit one path=value token per nonempty leaf, retaining list context."""
    tokens = []

    def visit(path, value):
        if isinstance(value, list):
            for item in value:
                visit(path, item)
            return
        if isinstance(value, dict):
            if path and "value" in value and "unit" in value:
                if is_measurement({"value": value["value"], "unit": value["unit"]}):
                    unit = _component(value["unit"])
                    if unit:
                        tokens.append(f"{path}={format_number(value['value'])}_{unit}")
                value = {k: v for k, v in value.items() if k not in ("value", "unit")}
            for key, item in value.items():
                name = _component(key).replace("%", "%25").replace(".", "%2e").replace("=", "%3d")
                if name:
                    visit(f"{path}.{name}" if path else name, item)
            return
        if isinstance(value, bool):
            text = str(value).lower()
        elif isinstance(value, (int, float)):
            text = format_number(value)
        elif isinstance(value, str):
            text = _component(value)
        else:
            return
        if text:
            tokens.append(f"{path}={text}")

    visit("", attributes or {})
    return tokens
