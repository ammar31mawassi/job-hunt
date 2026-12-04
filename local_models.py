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


QWEN4_ALIAS = "job-hunt-qwen4"
QWEN4_ENDPOINT = "http://host.docker.internal:18244"


def qwen4_request(path, *, body=None, timeout=4):
    key = os.getenv("QWEN4_CRITIC_KEY")
    with requests.Session() as session:
        session.trust_env = False
        response = session.request("POST" if body is not None else "GET", QWEN4_ENDPOINT + path,
                                   headers={"Authorization": f"Bearer {key}"}, json=body, timeout=timeout,
                                   allow_redirects=False)
        if response.is_redirect:
            raise ValueError("Local Qwen 4 endpoint redirected")
        response.raise_for_status()
        return response.json()


def qwen4_critic(system, payload, schema):
    body = {"model": QWEN4_ALIAS, "stream": False, "temperature": 0, "max_tokens": 600,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "job_eligibility_review", "strict": True, "schema": schema}}}
    try:
        reply = qwen4_request("/v1/chat/completions", body=body, timeout=(4, 240))
        value = json.loads(reply["choices"][0]["message"]["content"])
        jsonschema.validate(value, schema)
        return value
    except (ValueError, TypeError, KeyError, IndexError, requests.RequestException, jsonschema.ValidationError) as exc:
        raise CVError(f"Qwen 4 second look unavailable ({type(exc).__name__})") from None


def qwen4_status():
    if not os.getenv("QWEN4_CRITIC_KEY") or os.getenv("HUNT_MODEL_PROVIDER", "ollama") != "ollama":
        return "disabled"
    try:
        data = qwen4_request("/v1/models")
        if any(entry["id"] == QWEN4_ALIAS for entry in data["data"]):
            return "available"
    except (ValueError, TypeError, KeyError, requests.RequestException):
        pass
    return "unavailable"
