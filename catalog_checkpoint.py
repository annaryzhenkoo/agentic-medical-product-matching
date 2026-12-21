"""Durable extraction progress, independent of the temporary publication directory."""
import hashlib
import json
import time
from pathlib import Path

from openai import APIConnectionError, APIResponseValidationError, APIStatusError


def digest(value):
    return hashlib.sha256(json.dumps(value, allow_nan=False).encode()).hexdigest()


def response_text(response):
    choices = getattr(response, "choices", None)
    if not choices or getattr(choices[0], "finish_reason", None) != "stop":
        raise ValueError("Incomplete model response, return complete JSON")
    content = getattr(getattr(choices[0], "message", None), "content", None)
    if not isinstance(content, str):
        raise ValueError("Missing JSON content")
    return content.strip()


def read_checkpoint(path):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and saved.get("checksum") == digest(saved.get("data")):
            return saved["data"]
    except (FileNotFoundError, ValueError):
        pass
    return None


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def run_extraction(directory: Path, label, pages, request, pending_ids):
    """Request returns checkpoint data and any remaining validation problems."""
    checkpoint = directory / "result.json"
    failure = directory / "failure.json"
    feedback = ""
    for attempt in range(1, 4):
        prefix = f"{label}: attempt {attempt}/3"
        try:
            data, error = request(feedback)
        except (ValueError, APIResponseValidationError, APIConnectionError, TimeoutError,
                APIStatusError) as exc:
            if isinstance(exc, APIStatusError) and exc.status_code < 500 and exc.status_code not in (408, 409, 429):
                raise
            error = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, (ValueError, APIResponseValidationError)):
                feedback = error
        else:
            save(checkpoint, {"checksum": digest(data), "data": data})
            if not error:
                failure.unlink(missing_ok=True)
                print(f"{prefix} successful", flush=True)
                return data
            feedback = error

        print(f"{prefix} failed - {error}", flush=True)
        if attempt < 3:
            time.sleep(2 ** (attempt - 1))

    save(failure, {"pages": pages, "article_ids": pending_ids(), "error": error, "attempts": 3})
    raise RuntimeError(f"Catalog preparation incomplete. {label} failed. See {failure}. "
                       "Resume with uv run python run_online.py")
