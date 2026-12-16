"""OpenAI Sentinel Token (FNV-1a PoW) helper for auth.openai.com login flows.

Adapted from MIT-licensed Sentinel token helpers in basketikun/chatgpt2api and
yang0/magpie-gptfree. Used by headless password/MFA verification flows.
"""

from __future__ import annotations

import base64
import json
import random
import time
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from curl_cffi.requests import Session


DEFAULT_SENTINEL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)
DEFAULT_SENTINEL_SEC_CH_UA = (
    '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"'
)
SENTINEL_REQ_URL = "https://sentinel.openai.com/backend-api/sentinel/req"


class SentinelTokenGenerator:
    """FNV-1a-32 proof-of-work generator for OpenAI Sentinel requests."""

    MAX_ATTEMPTS = 500_000
    ERROR_PREFIX = "wQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D"

    def __init__(self, device_id: str, ua: str) -> None:
        self.device_id = device_id
        self.user_agent = ua
        self.sid = str(uuid.uuid4())

    @staticmethod
    def _fnv1a_32(text: str) -> str:
        h = 2166136261
        for ch in text:
            h ^= ord(ch)
            h = (h * 16777619) & 0xFFFFFFFF
        h ^= h >> 16
        h = (h * 2246822507) & 0xFFFFFFFF
        h ^= h >> 13
        h = (h * 3266489909) & 0xFFFFFFFF
        h ^= h >> 16
        return format(h & 0xFFFFFFFF, "08x")

    def _get_config(self) -> list[object]:
        perf_now = random.uniform(1000, 50000)
        return [
            "1920x1080",
            time.strftime(
                "%a %b %d %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)",
                time.gmtime(),
            ),
            4294705152,
            random.random(),
            self.user_agent,
            "https://sentinel.openai.com/sentinel/20260124ceb8/sdk.js",
            None,
            None,
            "en-US",
            random.random(),
            random.choice(
                [
                    "vendorSub-undefined",
                    "plugins-undefined",
                    "mimeTypes-undefined",
                    "hardwareConcurrency-undefined",
                ]
            ),
            random.choice(
                ["location", "implementation", "URL", "documentURI", "compatMode"]
            ),
            random.choice(
                ["Object", "Function", "Array", "Number", "parseFloat", "undefined"]
            ),
            perf_now,
            self.sid,
            "",
            random.choice([4, 8, 12, 16]),
            time.time() * 1000 - perf_now,
        ]

    @staticmethod
    def _b64(data: object) -> str:
        encoded = json.dumps(
            data,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return base64.b64encode(encoded).decode("ascii")

    def generate_requirements_token(self) -> str:
        data = self._get_config()
        data[3] = 1
        data[9] = round(random.uniform(5, 50))
        return "gAAAAAC" + self._b64(data)

    def generate_token(self, seed: str, difficulty: str) -> str:
        start = time.time()
        data = self._get_config()
        target = str(difficulty or "0")
        target_len = len(target)
        for attempt in range(self.MAX_ATTEMPTS):
            data[3] = attempt
            data[9] = round((time.time() - start) * 1000)
            payload = self._b64(data)
            if self._fnv1a_32(seed + payload)[:target_len] <= target:
                return "gAAAAAB" + payload + "~S"
        return "gAAAAAB" + self.ERROR_PREFIX + self._b64(str(None))


def build_sentinel_token(
    session: "Session",
    device_id: str,
    flow: str,
    *,
    user_agent: str = "",
    sec_ch_ua: str = "",
    timeout: float = 20.0,
) -> tuple[str, str]:
    """Fetch a Sentinel challenge and return (sentinel_header, oai_sc_cookie)."""
    ua = user_agent or DEFAULT_SENTINEL_USER_AGENT
    ch_ua = sec_ch_ua or DEFAULT_SENTINEL_SEC_CH_UA
    generator = SentinelTokenGenerator(device_id, ua)
    response = session.post(
        SENTINEL_REQ_URL,
        data=json.dumps(
            {
                "p": generator.generate_requirements_token(),
                "id": device_id,
                "flow": flow,
            }
        ),
        headers={
            "Content-Type": "text/plain;charset=UTF-8",
            "Referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html",
            "Origin": "https://sentinel.openai.com",
            "User-Agent": ua,
            "sec-ch-ua": ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        },
        timeout=timeout,
    )

    try:
        data = response.json() if response.text else {}
    except Exception:
        fallback = json.dumps(
            {
                "p": generator.generate_requirements_token(),
                "t": "",
                "c": "",
                "id": device_id,
                "flow": flow,
            },
            separators=(",", ":"),
        )
        return fallback, ""

    token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
    if int(getattr(response, "status_code", 0) or 0) != 200 or not token:
        raise RuntimeError(f"sentinel_req_failed_{getattr(response, 'status_code', 0)}")

    pow_data = data.get("proofofwork") if isinstance(data, dict) else None
    pow_dict = pow_data if isinstance(pow_data, dict) else {}
    if pow_dict.get("required") and pow_dict.get("seed"):
        p_value = generator.generate_token(
            str(pow_dict.get("seed") or ""),
            str(pow_dict.get("difficulty") or "0"),
        )
    else:
        p_value = generator.generate_requirements_token()

    sentinel_value = json.dumps(
        {"p": p_value, "t": "", "c": token, "id": device_id, "flow": flow},
        separators=(",", ":"),
    )
    oai_sc_value = "0" + token
    return sentinel_value, oai_sc_value
