"""Optional local inference for screening. Evidence CV retains its Ollama worker."""

import json
import os
from urllib.parse import urlsplit

import jsonschema
import requests

from extract import CVError


def magnitude_config():
    base = os.getenv("MAGNITUDE_URL") or "http://magnitude:10100/inference/v1"
    url = urlsplit(base)
    if (url.scheme != "http" or url.hostname not in {"magnitude", "host.docker.internal", "localhost", "127.0.0.1"}
            or url.username or url.password or url.query or url.fragment or url.path.rstrip("/") != "/inference/v1"):
        raise ValueError("MAGNITUDE_URL must point to a local Magnitude inference endpoint")
    model = os.getenv("MAGNITUDE_MODEL")
    if not model:
        raise ValueError("Set MAGNITUDE_MODEL to a model shown by the local Magnitude server")
    return base.rstrip("/"), model


def magnitude_request(method, path, *, body=None, timeout=15):
    base, _ = magnitude_config()
    key = os.getenv("MAGNITUDE_NETWORK_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with requests.Session() as session:
        session.trust_env = False
        response = session.request(method, base + path, headers=headers, json=body, timeout=timeout, allow_redirects=False)
        if response.is_redirect:
            raise ValueError("Magnitude endpoint redirected")
        response.raise_for_status()
        return response.json()


def magnitude_json(system, payload, schema):
    _, model = magnitude_config()
    body = {"model": model, "stream": False, "temperature": 0, "max_tokens": 1800,
            "messages": [{"role": "system", "content": system + "\nReturn only a JSON object matching this schema:\n" + json.dumps(schema)},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]}
    last = None
    for _ in range(2):
        try:
            reply = magnitude_request("POST", "/chat/completions", body=body, timeout=(6, 300))
            value = json.loads(reply["choices"][0]["message"]["content"])
            jsonschema.validate(value, schema)
            return value
        except (ValueError, TypeError, KeyError, IndexError, requests.RequestException, jsonschema.ValidationError) as exc:
            last = exc
    raise CVError(f"Local Magnitude screening failed ({type(last).__name__})")


def check_magnitude():
    _, model = magnitude_config()
    tags = magnitude_request("GET", "/models")
    if model not in {entry["id"] for entry in tags["data"]}:
        raise ValueError("The configured screening model is missing from Magnitude")
    return model
