from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel


OFFICIAL_API_BASE_URL = "https://qyapi.weixin.qq.com"
FAILED_LOOKUP_BACKOFF_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 10
DEFAULT_SIGNATURE_WINDOW_SECONDS = 60


@dataclass(slots=True)
class ProxyConfig:
    corp_id: str
    app_secret: str
    shared_secret: str
    allowed_instance_ids: set[str]
    host: str = "0.0.0.0"
    port: int = 18121
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    signature_window_seconds: int = DEFAULT_SIGNATURE_WINDOW_SECONDS

    @classmethod
    def from_file(cls, path: Path) -> "ProxyConfig":
        data = json.loads(path.read_text(encoding="utf-8"))
        allowed = {
            str(item).strip()
            for item in data.get("allowed_instance_ids", [])
            if str(item).strip()
        }
        return cls(
            corp_id=str(data.get("corp_id", "")).strip(),
            app_secret=str(data.get("app_secret", "")).strip(),
            shared_secret=str(data.get("shared_secret", "")).strip(),
            allowed_instance_ids=allowed,
            host=str(data.get("host", "0.0.0.0")).strip() or "0.0.0.0",
            port=int(data.get("port", 18121) or 18121),
            timeout_seconds=max(int(data.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS) or DEFAULT_TIMEOUT_SECONDS), 1),
            signature_window_seconds=max(
                int(data.get("signature_window_seconds", DEFAULT_SIGNATURE_WINDOW_SECONDS) or DEFAULT_SIGNATURE_WINDOW_SECONDS),
                5,
            ),
        )

    def validate(self) -> None:
        if not self.corp_id:
            raise RuntimeError("config missing corp_id")
        if not self.app_secret:
            raise RuntimeError("config missing app_secret")
        if not self.shared_secret:
            raise RuntimeError("config missing shared_secret")
        if not self.allowed_instance_ids:
            raise RuntimeError("config missing allowed_instance_ids")


def build_app(config: ProxyConfig) -> FastAPI:
    app = FastAPI(title="WxWork User Resolver Proxy", version="1.0.0")

    access_token = ""
    access_token_expire_at = 0.0
    negative_cache: dict[str, float] = {}

    class ResolveRequest(BaseModel):
        user_id: str

    class ResolveResponse(BaseModel):
        ok: bool
        user_id: str
        user_name: str = ""
        source: str = "wxwork_user_get"
        error: str = ""

    def build_signature(*, instance_id: str, timestamp: str, body: str) -> str:
        secret = config.shared_secret.encode("utf-8")
        message = f"{instance_id}\n{timestamp}\n{body}".encode("utf-8")
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    def verify_signature(*, instance_id: str, timestamp: str, signature: str, body: str) -> None:
        if not instance_id or instance_id not in config.allowed_instance_ids:
            raise HTTPException(status_code=403, detail="forbidden")

        try:
            ts_value = int(timestamp)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid timestamp") from exc

        if abs(int(time.time()) - ts_value) > config.signature_window_seconds:
            raise HTTPException(status_code=401, detail="signature expired")

        expected = build_signature(instance_id=instance_id, timestamp=timestamp, body=body)
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(status_code=401, detail="invalid signature")

    async def get_access_token() -> str:
        nonlocal access_token, access_token_expire_at
        if access_token and time.time() < access_token_expire_at:
            return access_token

        timeout = httpx.Timeout(config.timeout_seconds)
        params = {
            "corpid": config.corp_id,
            "corpsecret": config.app_secret,
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{OFFICIAL_API_BASE_URL}/cgi-bin/gettoken", params=params)
            response.raise_for_status()
            data = response.json()

        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"gettoken failed: {data.get('errmsg', 'unknown error')} ({data.get('errcode')})")

        access_token = str(data.get("access_token", "")).strip()
        if not access_token:
            raise RuntimeError("gettoken response missing access_token")

        expires_in = int(data.get("expires_in", 7200) or 7200)
        access_token_expire_at = time.time() + max(expires_in - 300, 60)
        return access_token

    async def query_user_name(user_id: str) -> str:
        nonlocal access_token, access_token_expire_at
        timeout = httpx.Timeout(config.timeout_seconds)
        token = await get_access_token()
        params = {"access_token": token, "userid": user_id}
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{OFFICIAL_API_BASE_URL}/cgi-bin/user/get", params=params)
            response.raise_for_status()
            data = response.json()

        if data.get("errcode", 0) == 40014:
            access_token = ""
            access_token_expire_at = 0.0
            token = await get_access_token()
            params["access_token"] = token
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(f"{OFFICIAL_API_BASE_URL}/cgi-bin/user/get", params=params)
                response.raise_for_status()
                data = response.json()

        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"user/get failed: {data.get('errmsg', 'unknown error')} ({data.get('errcode')})")
        return str(data.get("name") or "").strip()

    @app.post("/api/wxwork/user/resolve", response_model=ResolveResponse)
    async def resolve_user_name(
        body: ResolveRequest,
        x_nekro_instance_id: str = Header(default=""),
        x_nekro_timestamp: str = Header(default=""),
        x_nekro_signature: str = Header(default=""),
    ) -> ResolveResponse:
        user_id = body.user_id.strip()
        if not user_id:
            raise HTTPException(status_code=400, detail="user_id required")

        request_body_json = body.model_dump_json()
        verify_signature(
            instance_id=x_nekro_instance_id,
            timestamp=x_nekro_timestamp,
            signature=x_nekro_signature,
            body=request_body_json,
        )

        negative_deadline = negative_cache.get(user_id, 0.0)
        if negative_deadline and time.time() < negative_deadline:
            return ResolveResponse(ok=False, user_id=user_id, error="negative cache active")

        try:
            user_name = await query_user_name(user_id)
        except Exception as exc:
            negative_cache[user_id] = time.time() + FAILED_LOOKUP_BACKOFF_SECONDS
            return ResolveResponse(ok=False, user_id=user_id, error=str(exc))

        if not user_name:
            negative_cache[user_id] = time.time() + FAILED_LOOKUP_BACKOFF_SECONDS
            return ResolveResponse(ok=False, user_id=user_id, error="empty user name")

        negative_cache.pop(user_id, None)
        return ResolveResponse(ok=True, user_id=user_id, user_name=user_name)

    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the WxWork user resolver proxy service.")
    default_config = Path(__file__).with_name("config.json")
    parser.add_argument("--config", default=str(default_config), help="Path to config.json")
    return parser.parse_args()


def main() -> Any:
    import uvicorn

    args = parse_args()
    config_path = Path(args.config).expanduser().resolve()
    proxy_config = ProxyConfig.from_file(config_path)
    proxy_config.validate()
    app = build_app(proxy_config)
    uvicorn.run(app, host=proxy_config.host, port=proxy_config.port)


if __name__ == "__main__":
    main()
