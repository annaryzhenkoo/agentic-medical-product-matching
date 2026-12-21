import json
import os
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI


BASE_DIR = Path(__file__).resolve().parents[1]
MODEL_NAME = "deepseek-ai/DeepSeek-V4-Pro-0813"
BATCH_SIZE = 5


@lru_cache(maxsize=1)
def get_client():
    load_dotenv(BASE_DIR / ".env")
    return OpenAI(
        api_key=os.environ["NEBIUS_API_KEY"],
        base_url="https://api.tokenfactory.nebius.com/v1/",
        timeout=300.0,
        max_retries=0,
    )


def request_records(client, model, prompt, input_data):
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": prompt
            },
            {
                "role": "user",
                "content": json.dumps(
                    input_data,
                    ensure_ascii=False
                )
            }
        ]
    )

    if response.choices[0].finish_reason != "stop":
        raise RuntimeError("Incomplete model response")

    raw = response.choices[0].message.content.strip()

    raw = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        raw
    )

    result = json.loads(raw)

    if not isinstance(result, list):
        raise ValueError("Expected a JSON array")

    return result


# Source unit -> (target unit, conversion factor)
UNIT_CONVERSIONS = {
    # Length
    "mm": ("mm", "1"),
    "cm": ("mm", "10"),
    "m": ("mm", "1000"),
    "µm": ("mm", "0.001"),
    "μm": ("mm", "0.001"),
    "inch": ("mm", "25.4"),
    "in": ("mm", "25.4"),
    "zoll": ("mm", "25.4"),

    # Volume
    "ml": ("ml", "1"),
    "mL": ("ml", "1"),
    "l": ("ml", "1000"),
    "L": ("ml", "1000"),
    "µl": ("ml", "0.001"),
    "µL": ("ml", "0.001"),
    "μl": ("ml", "0.001"),

    # Mass
    "g": ("g", "1"),
    "kg": ("g", "1000"),
    "mg": ("g", "0.001")
}


def save_json(path, data):

    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8"
    )


def normalize_measurements(data):
    """
    Recursively convert numerical measurements
    into canonical units.
    """

    if isinstance(data, list):
        return [
            normalize_measurements(item)
            for item in data
        ]

    if not isinstance(data, dict):
        return data

    if (
        set(data) == {"value", "unit"}
        and type(data["value"]) in (int, float)
        and isinstance(data["unit"], str)
    ):

        unit = data["unit"].strip()

        if unit in UNIT_CONVERSIONS:

            target_unit, factor = UNIT_CONVERSIONS[unit]

            converted = (
                Decimal(str(data["value"]))
                * Decimal(factor)
            )

            return {
                "value": float(converted),
                "unit": target_unit
            }

    return {
        key: normalize_measurements(value)
        for key, value in data.items()
    }
