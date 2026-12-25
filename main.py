import os
import json
import hmac
import re
from datetime import datetime, timezone
import logging
import time
from pathlib import Path
from typing import Optional, Any, Dict
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Header, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

APP_NAME = "Maverickframe HH + Rabota.by MVP Bridge"
TOKEN_DIR = Path("/tmp")

LOG_LEVEL = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("maverickframe_hh_bridge")
logger.setLevel(LOG_LEVEL)

# Why the last refresh_tokens() call failed, per provider. Never contains secrets.
LAST_REFRESH_ERROR: Dict[str, str] = {}

# Safety margin (seconds) subtracted from expires_in when computing expires_at.
TOKEN_EXPIRY_MARGIN = 300


def token_store_url() -> Optional[str]:
    return os.getenv("TOKEN_STORE_URL") or os.getenv("GOOGLE_APPS_SCRIPT_URL")


PROVIDERS = {
    "hh": {
        "api": os.getenv("HH_API_URL", "https://api.hh.ru"),
        "auth": os.getenv("HH_AUTH_URL", "https://hh.ru/oauth/authorize"),
        "token": os.getenv("HH_TOKEN_URL", "https://api.hh.ru/token"),
        "client_id": "HH_CLIENT_ID",
        "client_secret": "HH_CLIENT_SECRET",
        "redirect_uri": "HH_REDIRECT_URI",
        "user_agent": "HH_USER_AGENT",
        "default_ua": "Maverickframe HR Assistant (conceptvibehr@gmail.com)",
        "token_file": TOKEN_DIR / "hh_tokens.json",
        "source": "HH",
    },
    "rabota": {
        "api": os.getenv("RABOTA_API_URL", "https://api.hh.ru"),
        "auth": os.getenv("RABOTA_AUTH_URL", "https://rabota.by/oauth/authorize"),
        "token": os.getenv("RABOTA_TOKEN_URL", "https://api.hh.ru/token"),
        "client_id": "RABOTA_CLIENT_ID",
        "client_secret": "RABOTA_CLIENT_SECRET",
        "redirect_uri": "RABOTA_REDIRECT_URI",
        "user_agent": "RABOTA_USER_AGENT",
        "default_ua": "Maverickframe HR Assistant (conceptvibehr@gmail.com)",
        "token_file": TOKEN_DIR / "rabota_tokens.json",
        "source": "Rabota.by",
    },
}

app = FastAPI(title=APP_NAME, version="0.6.0")


def env(name: str, required: bool = True) -> Optional[str]:
    value = os.getenv(name)
    if required and not value:
        raise HTTPException(status_code=500, detail=f"Missing environment variable: {name}")
    return value


def provider(name: str) -> Dict[str, Any]:
    if name not in PROVIDERS:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {name}")
    return PROVIDERS[name]


def _safe_json(response: httpx.Response) -> Dict[str, Any]:
    try:
        data = response.json()
        if isinstance(data, dict):
            return data
        return {"ok": False, "raw": data}
    except Exception:
        return {"ok": False, "text": response.text[:2000]}


def _with_expires_at(tokens: Any) -> Any:
    """Store an absolute expiry timestamp (with safety margin) when expires_in is usable."""
    if not isinstance(tokens, dict):
        return tokens
    try:
        tokens["expires_at"] = time.time() + int(tokens.get("expires_in")) - TOKEN_EXPIRY_MARGIN
    except (TypeError, ValueError):
        logger.warning("Token payload has no usable expires_in; expires_at not tracked")
    return tokens


def _expires_at_of(tokens: Any) -> Optional[float]:
    if not isinstance(tokens, dict) or tokens.get("expires_at") is None:
        return None
    try:
        return float(tokens.get("expires_at"))
    except (TypeError, ValueError):
        return None


def _token_summary(tokens: Any) -> Dict[str, Any]:
    if not isinstance(tokens, dict):
        return {"has_tokens": False}
    return {
        "has_tokens": True,
        "has_access_token": bool(tokens.get("access_token")),
        "has_refresh_token": bool(tokens.get("refresh_token")),
        "token_type": tokens.get("token_type"),
        "expires_in": tokens.get("expires_in"),
        "keys": sorted(tokens.keys()),
    }


def _response_summary(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    summary: Dict[str, Any] = {}
    for key, value in data.items():
        if key == "tokens":
            summary[key] = _token_summary(value)
        elif key in {"access_token", "refresh_token", "id_token"}:
            summary[key] = "<redacted>"
        elif isinstance(value, str) and len(value) > 500:
            summary[key] = value[:500] + "...<truncated>"
        else:
            summary[key] = value
    return summary


def _apps_script_host(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc or "unknown-host"


def _cache_tokens_local(provider_name: str, tokens: Dict[str, Any], source: str) -> bool:
    token_file = PROVIDERS.get(provider_name, {}).get("token_file")
    if not token_file:
        return False
    try:
        token_file.write_text(json.dumps(tokens, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception as exc:
        logger.warning("Could not cache %s tokens locally: %s", provider_name, exc)
        return False


def _bounded_int(value: int, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _compact_user(me_data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": me_data.get("id"),
        "email": me_data.get("email"),
        "first_name": me_data.get("first_name"),
        "last_name": me_data.get("last_name"),
        "is_employer": me_data.get("is_employer"),
        "is_hiring_manager": me_data.get("is_hiring_manager"),
    }


def _compact_employer(employer: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(employer.get("id")) if employer.get("id") is not None else None,
        "name": employer.get("name"),
        "alternate_url": employer.get("alternate_url"),
    }


def extract_employer_info(me_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    employer = me_data.get("employer")
    if isinstance(employer, dict) and employer.get("id"):
        return _compact_employer(employer)
    employers = me_data.get("employers")
    if isinstance(employers, list):
        for item in employers:
            if isinstance(item, dict) and item.get("id"):
                return _compact_employer(item)
    manager = me_data.get("manager")
    if isinstance(manager, dict):
        manager_employer = manager.get("employer")
        if isinstance(manager_employer, dict) and manager_employer.get("id"):
            return _compact_employer(manager_employer)
    return None


def require_employer_info(provider_name: str, me_data: Dict[str, Any]) -> Dict[str, Any]:
    employer_info = extract_employer_info(me_data)
    if employer_info and employer_info.get("id"):
        return employer_info
    raise HTTPException(status_code=400, detail={"error": f"No employer account found for {provider_name}.", "me_keys": sorted(me_data.keys())})


async def apps_script_post_json(url: str, payload: Dict[str, Any]) -> tuple[int, Dict[str, Any], str]:
    current_url = url
    last_text = ""
    method = "POST"
    action = payload.get("action", "save_candidate")
    provider_name = payload.get("provider")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for attempt in range(1, 6):
            if method == "POST":
                response = await client.post(current_url, json=payload)
            else:
                response = await client.get(current_url)
            last_text = response.text
            logger.info("Apps Script %s action=%s attempt=%s status=%s", method, action, attempt, response.status_code)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return response.status_code, {"ok": False, "error": "redirect without location"}, last_text
                current_url = str(response.url.join(location))
                if response.status_code in (301, 302, 303):
                    method = "GET"
                continue
            data = _safe_json(response)
            return response.status_code, data, last_text
    return 599, {"ok": False, "error": "too many redirects"}, last_text


async def apps_script_action(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = env("GOOGLE_APPS_SCRIPT_URL")
    status_code, data, text = await apps_script_post_json(url, {**payload, "action": action})
    if status_code >= 400:
        raise HTTPException(status_code=status_code, detail=text)
    if isinstance(data, dict) and data.get("ok") is False:
        raise HTTPException(status_code=502, detail=data)
    return data


async def save_tokens_remote(provider_name: str, tokens: Dict[str, Any]) -> bool:
    url = token_store_url()
    if not url:
        return False
    try:
        status_code, data, _text = await apps_script_post_json(url, {"action": "save_token", "provider": provider_name, "tokens": tokens})
        return status_code < 400 and data.get("ok") is not False and data.get("saved") is True
    except Exception:
        return False


async def load_tokens_remote(provider_name: str) -> Optional[Dict[str, Any]]:
    url = token_store_url()
    if not url:
        return None
    try:
        status_code, data, _text = await apps_script_post_json(url, {"action": "load_token", "provider": provider_name})
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if isinstance(tokens, dict) and tokens.get("access_token"):
            _cache_tokens_local(provider_name, tokens, "remote POST load")
            return tokens
    except Exception as exc:
        logger.exception("Token remote POST load error for %s: %s", provider_name, exc)
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(url, params={"action": "load_token", "provider": provider_name})
        data = _safe_json(response)
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if isinstance(tokens, dict) and tokens.get("access_token"):
            _cache_tokens_local(provider_name, tokens, "remote GET load")
            return tokens
    except Exception as exc:
        logger.exception("Token remote GET load error for %s: %s", provider_name, exc)
    return None


async def save_tokens(provider_name: str, tokens: Dict[str, Any]) -> bool:
    provider(provider_name)
    _with_expires_at(tokens)
    _cache_tokens_local(provider_name, tokens, "provider save")
    return await save_tokens_remote(provider_name, tokens)


async def load_tokens(provider_name: str) -> Dict[str, Any]:
    token_file = provider(provider_name)["token_file"]
    if token_file.exists():
        try:
            tokens = json.loads(token_file.read_text(encoding="utf-8"))
            if tokens.get("access_token"):
                return tokens
        except Exception as exc:
            logger.warning("Could not read local token cache for %s: %s", provider_name, exc)
    remote_tokens = await load_tokens_remote(provider_name)
    if remote_tokens:
        return remote_tokens
    raise HTTPException(status_code=401, detail=f"{provider_name} is not authorized yet.")


async def refresh_tokens(provider_name: str, tokens: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        LAST_REFRESH_ERROR[provider_name] = "no refresh_token stored"
        return None
    p = provider(provider_name)
    try:
        client_id = env(p["client_id"])
        client_secret = env(p["client_secret"])
    except HTTPException as exc:
        LAST_REFRESH_ERROR[provider_name] = f"config error: {exc.detail}"
        logger.warning("Token refresh config error for %s: %s", provider_name, exc.detail)
        return None
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    headers = {"HH-User-Agent": env(p["user_agent"], required=False) or p["default_ua"]}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.post(p["token"], data=data, headers=headers)
        if response.status_code >= 400:
            LAST_REFRESH_ERROR[provider_name] = f"HTTP {response.status_code}: {response.text[:300]}"
            logger.warning("Token refresh failed for %s: HTTP %s", provider_name, response.status_code)
            return None
        new_tokens = response.json()
        if not isinstance(new_tokens, dict) or not new_tokens.get("access_token"):
            LAST_REFRESH_ERROR[provider_name] = f"HTTP {response.status_code}: no access_token in token response"
            return None
        if "refresh_token" not in new_tokens and refresh_token:
            new_tokens["refresh_token"] = refresh_token
        await save_tokens(provider_name, new_tokens)
        LAST_REFRESH_ERROR.pop(provider_name, None)
        return new_tokens
    except Exception as exc:
        logger.exception("Token refresh error for %s: %s", provider_name, exc)
        LAST_REFRESH_ERROR[provider_name] = f"exception: {type(exc).__name__}: {str(exc)[:300]}"
        return None


async def api_request_with_tokens(provider_name: str, tokens: Dict[str, Any], method: str, path: str, **kwargs):
    p = provider(provider_name)
    refresh_attempted = False
    expires_at = _expires_at_of(tokens)
    if expires_at is not None and time.time() >= expires_at:
        refresh_attempted = True
        proactive_tokens = await refresh_tokens(provider_name, tokens)
        if proactive_tokens and proactive_tokens.get("access_token"):
            tokens = proactive_tokens
        else:
            logger.warning("Proactive token refresh failed for %s: %s", provider_name, LAST_REFRESH_ERROR.get(provider_name))
    headers = kwargs.pop("headers", {})
    headers.update({
        "Authorization": f"Bearer {tokens['access_token']}",
        "HH-User-Agent": env(p["user_agent"], required=False) or p["default_ua"],
    })
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        response = await client.request(method, f"{p['api']}{path}", headers=headers, **kwargs)
    if response.status_code == 401:
        refresh_attempted = True
        new_tokens = await refresh_tokens(provider_name, tokens)
        if new_tokens and new_tokens.get("access_token"):
            headers["Authorization"] = f"Bearer {new_tokens['access_token']}"
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                response = await client.request(method, f"{p['api']}{path}", headers=headers, **kwargs)
    if response.status_code == 401 and refresh_attempted:
        raise HTTPException(status_code=401, detail={
            "error": f"{provider_name} authorization failed and the token refresh did not recover it.",
            "provider": provider_name,
            "api_response": response.text[:300],
            "refresh_error": LAST_REFRESH_ERROR.get(provider_name),
            "hint": f"Re-authorize at /auth/{provider_name}/start (or try POST /auth/{provider_name}/refresh first).",
        })
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text)
    if not response.content:
        return {"ok": True, "status_code": response.status_code}
    try:
        return response.json()
    except ValueError:
        return {"ok": True, "status_code": response.status_code, "text": response.text[:500]}


async def api_request(provider_name: str, method: str, path: str, **kwargs):
    tokens = await load_tokens(provider_name)
    return await api_request_with_tokens(provider_name, tokens, method, path, **kwargs)


@app.get("/")
def root():
    return {"ok": True, "service": APP_NAME, "hh_vacancies_mine": "/hh/vacancies_mine"}


@app.get("/health")
def health():
    return {"ok": True}


# Dedicated server-to-server endpoint. Neither caller-controlled IDs nor
# the OAuth credentials are exposed. The key is scoped to this route only.
RABOTA_COUNTERS_MAX = 2147483647


def _counter_scope():
    """Only the service's private configuration can specify the fixed scope."""
    try:
        scope = json.loads(os.getenv("RABOTA_COUNTERS_SCOPE", ""))
        employer = scope["employerId"]
        ids = scope["vacancyIds"]
        archive = scope["archiveId"]
        if (
            not isinstance(employer, str) or not re.fullmatch(r"[0-9]+", employer)
            or not isinstance(ids, list) or len(ids) != 3
            or any(not isinstance(id, str) or not re.fullmatch(r"[0-9]+", id) for id in ids)
            or len(set(ids)) != 3 or archive not in ids
        ):
            raise ValueError
        return employer, ids, archive
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=503, detail="Counter scope unavailable") from None


def _valid_vacancy_counter(value: Any) -> bool:
    return type(value) is int and 0 <= value <= RABOTA_COUNTERS_MAX


@app.get("/rabota/crm/vacancy-counters")
async def rabota_crm_vacancy_counters(
    response: Response,
    key: Optional[str] = Header(default=None, alias="X-Rabota-Counters-Key"),
):
    configured = os.getenv("RABOTA_COUNTERS_KEY", "")
    if len(configured) < 32 or not key or not hmac.compare_digest(
        configured.encode("utf-8"), key.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Counter access denied")
    response.headers["Cache-Control"] = "no-store"
    employer_id, vacancy_ids, archive_id = _counter_scope()

    async def read(path: str):
        try:
            return await api_request("rabota", "GET", path, params={"host": "rabota.by"})
        except (HTTPException, httpx.HTTPError):
            raise HTTPException(status_code=502, detail="Rabota.by counter source unavailable") from None

    me = await read("/me")
    employer = extract_employer_info(me) if isinstance(me, dict) else None
    if not isinstance(me, dict) or me.get("is_employer") is not True or (
        employer or {}
    ).get("id") != employer_id:
        raise HTTPException(status_code=502, detail="Unexpected Rabota.by employer")

    vacancies = []
    unavailable = []
    for vacancy_id in vacancy_ids:
        vacancy = await read(f"/vacancies/{vacancy_id}")
        owner = vacancy.get("employer") if isinstance(vacancy, dict) else None
        url = vacancy.get("alternate_url") if isinstance(vacancy, dict) else None
        if (
            not isinstance(vacancy, dict)
            or str(vacancy.get("id")) != vacancy_id
            or not isinstance(owner, dict)
            or str(owner.get("id")) != employer_id
            or not isinstance(url, str)
            or urlparse(url).scheme != "https"
            or urlparse(url).netloc != "rabota.by"
            or urlparse(url).path != f"/vacancy/{vacancy_id}"
        ):
            raise HTTPException(status_code=502, detail="Unexpected Rabota.by vacancy")
        counters = vacancy.get("counters")
        if counters is not None and not isinstance(counters, dict):
            raise HTTPException(status_code=502, detail="Invalid Rabota.by counters")
        counters = counters or {}
        values = [counters.get("views"), counters.get("responses")]
        if any(value is not None and not _valid_vacancy_counter(value) for value in values):
            raise HTTPException(status_code=502, detail="Invalid Rabota.by counters")
        if any(value is None for value in values):
            if vacancy_id == archive_id and vacancy.get("archived") is True:
                unavailable.append({"externalId": vacancy_id, "reason": "missing_archived_counters"})
                continue
            raise HTTPException(status_code=502, detail="Incomplete Rabota.by counters")
        vacancies.append({
            "externalId": vacancy_id,
            "views": values[0],
            "responses": values[1],
        })

    return {
        "employerId": employer_id,
        "host": "rabota.by",
        "observedAt": datetime.now(timezone.utc).isoformat(),
        "vacancies": vacancies,
        "unavailable": unavailable,
        "revision": os.getenv("RENDER_GIT_COMMIT"),
    }


@app.get("/auth/{provider_name}/start")
def auth_start(provider_name: str, state: Optional[str] = None):
    p = provider(provider_name)
    auth_params = {"response_type": "code", "client_id": env(p["client_id"]), "redirect_uri": env(p["redirect_uri"])}
    if state:
        auth_params["state"] = state
    return RedirectResponse(f"{p['auth']}?{urlencode(auth_params)}")


@app.get("/auth/hh/employer/start")
def hh_employer_auth_start():
    return auth_start("hh", state="hh_employer")


@app.get("/auth/{provider_name}/callback")
async def auth_callback(provider_name: str, code: str, state: Optional[str] = None):
    p = provider(provider_name)
    data = {
        "grant_type": "authorization_code",
        "client_id": env(p["client_id"]),
        "client_secret": env(p["client_secret"]),
        "redirect_uri": env(p["redirect_uri"]),
        "code": code,
    }
    headers = {"HH-User-Agent": env(p["user_agent"], required=False) or p["default_ua"]}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        response = await client.post(p["token"], data=data, headers=headers)
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text)
    tokens = _with_expires_at(response.json())
    employer_info = None
    if provider_name == "hh" and state == "hh_employer":
        me_data = await api_request_with_tokens("hh", tokens, "GET", "/me")
        employer_info = require_employer_info("hh", me_data)
    remote_saved = await save_tokens(provider_name, tokens)
    result = {"ok": True, "remote_saved": remote_saved, "state": state, "message": f"{provider_name} authorized successfully."}
    if employer_info:
        result["employer"] = employer_info
    return result


@app.get("/auth/{provider_name}/refresh")
@app.post("/auth/{provider_name}/refresh")
async def auth_refresh(provider_name: str):
    """Force a refresh_token exchange. Never returns token values themselves."""
    provider(provider_name)
    tokens = await load_tokens(provider_name)
    new_tokens = await refresh_tokens(provider_name, tokens)
    if new_tokens and new_tokens.get("access_token"):
        return {
            "ok": True,
            "provider": provider_name,
            "expires_at": new_tokens.get("expires_at"),
            "expires_in": new_tokens.get("expires_in"),
            "has_refresh_token": bool(new_tokens.get("refresh_token")),
            "error": None,
        }
    return {
        "ok": False,
        "provider": provider_name,
        "expires_at": tokens.get("expires_at"),
        "has_refresh_token": bool(tokens.get("refresh_token")),
        "error": LAST_REFRESH_ERROR.get(provider_name, "refresh failed"),
        "hint": f"Re-authorize at /auth/{provider_name}/start",
    }


@app.get("/{provider_name}/me")
async def me(provider_name: str):
    provider(provider_name)
    return await api_request(provider_name, "GET", "/me")


@app.get("/hh/employer")
async def hh_employer():
    me_data = await api_request("hh", "GET", "/me")
    employer_info = require_employer_info("hh", me_data)
    return {"ok": True, "provider": "hh", "user": _compact_user(me_data), "employer": employer_info}


@app.get("/{provider_name}/vacancies")
async def vacancies(provider_name: str, employer_id: Optional[str] = None, page: int = 0, per_page: int = 20):
    provider(provider_name)
    employer_info = None
    if not employer_id:
        me_data = await api_request(provider_name, "GET", "/me")
        employer_info = require_employer_info(provider_name, me_data)
        employer_id = employer_info["id"]
    if provider_name == "rabota":
        return await api_request(provider_name, "GET", "/vacancies", params={"employer_id": employer_id, "page": page, "per_page": per_page})
    data = await api_request(provider_name, "GET", f"/employers/{employer_id}/vacancies", params={"page": page, "per_page": per_page})
    if isinstance(data, dict) and employer_info:
        data.setdefault("employer", employer_info)
    return data


@app.get("/hh/employer/vacancies")
async def hh_employer_vacancies(employer_id: Optional[str] = None, page: int = 0, per_page: int = 20):
    return await vacancies("hh", employer_id=employer_id, page=page, per_page=per_page)


@app.get("/{provider_name}/vacancies_mine")
async def vacancies_mine(provider_name: str, page: int = 0, per_page: int = 20):
    """List ALL own vacancies for authenticated employer.
    Tries multiple HH API approaches including hh.kz regional host."""
    provider(provider_name)

    # Get manager info first
    me_data = await api_request(provider_name, "GET", "/me")
    manager_id = None
    employer_id = None
    manager = me_data.get("manager")
    if isinstance(manager, dict):
        manager_id = manager.get("id")
    employer = me_data.get("employer")
    if isinstance(employer, dict):
        employer_id = employer.get("id")

    errors = []

    # Approach 1: /vacancies/mine
    try:
        data = await api_request(provider_name, "GET", "/vacancies/mine", params={"page": page, "per_page": per_page})
        if isinstance(data, dict) and "items" in data:
            data["_source"] = "vacancies/mine"
            return data
    except HTTPException as e:
        errors.append({"path": "/vacancies/mine", "error": str(e.detail)[:200]})

    # Approach 2: /vacancies?manager_id=X (search by manager)
    if manager_id:
        try:
            data = await api_request(provider_name, "GET", "/vacancies", params={"manager_id": manager_id, "page": page, "per_page": per_page})
            if isinstance(data, dict) and ("items" in data or "found" in data):
                data["_source"] = f"vacancies?manager_id={manager_id}"
                return data
        except HTTPException as e:
            errors.append({"path": f"/vacancies?manager_id={manager_id}", "error": str(e.detail)[:200]})

    # Approach 3: /vacancies?manager_id=X&host=hh.kz (Kazakhstan regional)
    if manager_id:
        try:
            data = await api_request(provider_name, "GET", "/vacancies", params={"manager_id": manager_id, "host": "hh.kz", "page": page, "per_page": per_page})
            if isinstance(data, dict) and ("items" in data or "found" in data):
                data["_source"] = f"vacancies?manager_id={manager_id}&host=hh.kz"
                return data
        except HTTPException as e:
            errors.append({"path": f"/vacancies?manager_id={manager_id}&host=hh.kz", "error": str(e.detail)[:200]})

    # Approach 4: /employers/{id}/vacancies/active
    if employer_id:
        try:
            data = await api_request(provider_name, "GET", f"/employers/{employer_id}/vacancies/active", params={"page": page, "per_page": per_page})
            if isinstance(data, dict) and ("items" in data or "found" in data):
                data["_source"] = f"employers/{employer_id}/vacancies/active"
                return data
        except HTTPException as e:
            errors.append({"path": f"/employers/{employer_id}/vacancies/active", "error": str(e.detail)[:200]})

    return {"ok": False, "message": "All vacancy endpoints returned errors", "tried": errors, "manager_id": manager_id, "employer_id": employer_id}


@app.get("/{provider_name}/negotiations")
async def negotiations(provider_name: str, vacancy_id: str, page: int = 0, per_page: int = 20):
    provider(provider_name)
    return await api_request(provider_name, "GET", "/negotiations", params={"vacancy_id": vacancy_id, "page": page, "per_page": per_page})


@app.get("/hh/employer/negotiations")
async def hh_employer_negotiations(vacancy_id: str, page: int = 0, per_page: int = 20):
    return await negotiations("hh", vacancy_id=vacancy_id, page=page, per_page=per_page)


@app.get("/{provider_name}/responses")
async def responses(provider_name: str, vacancy_id: str, page: int = 0, per_page: int = 20, collection: str = "response"):
    provider(provider_name)
    return await api_request(provider_name, "GET", f"/negotiations/{collection}", params={"vacancy_id": vacancy_id, "page": page, "per_page": per_page})


@app.get("/hh/employer/responses")
async def hh_employer_responses(vacancy_id: str, page: int = 0, per_page: int = 20, collection: str = "response"):
    return await responses("hh", vacancy_id=vacancy_id, page=page, per_page=per_page, collection=collection)


@app.get("/{provider_name}/responses_short")
async def responses_short(provider_name: str, vacancy_id: str, page: int = 0, per_page: int = 20, collection: str = "response"):
    provider(provider_name)
    data = await responses(provider_name, vacancy_id, page, per_page, collection=collection)
    short_items = []
    for item in data.get("items", []):
        resume = item.get("resume") or {}
        short_items.append({
            "id": item.get("id"),
            "state": (item.get("state") or {}).get("name") if isinstance(item.get("state"), dict) else item.get("state"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "resume_id": resume.get("id"),
            "first_name": resume.get("first_name"),
            "last_name": resume.get("last_name"),
            "middle_name": resume.get("middle_name"),
            "title": resume.get("title"),
            "age": resume.get("age"),
            "area": (resume.get("area") or {}).get("name") if isinstance(resume.get("area"), dict) else resume.get("area"),
            "url": resume.get("alternate_url") or resume.get("url"),
        })
    return {"found": data.get("found"), "page": data.get("page"), "pages": data.get("pages"), "per_page": data.get("per_page"), "items": short_items}


@app.get("/hh/employer/responses_short")
async def hh_employer_responses_short(vacancy_id: str, page: int = 0, per_page: int = 20, collection: str = "response"):
    return await responses_short("hh", vacancy_id=vacancy_id, page=page, per_page=per_page, collection=collection)


@app.get("/{provider_name}/resume/{resume_id}")
async def resume(provider_name: str, resume_id: str):
    provider(provider_name)
    return await api_request(provider_name, "GET", f"/resumes/{resume_id}")


@app.get("/gmail/hh/emails")
async def gmail_hh_emails(query: Optional[str] = None, max_results: int = 10, newer_than_days: int = 30, unread_only: bool = False, include_body: bool = False):
    payload = {
        "query": query,
        "max_results": _bounded_int(max_results, 10, 1, 50),
        "newer_than_days": _bounded_int(newer_than_days, 30, 1, 365),
        "unread_only": unread_only,
        "include_body": include_body,
    }
    return await apps_script_action("read_hh_emails", payload)


@app.get("/debug/{provider_name}/token_status")
async def token_status(provider_name: str):
    token_file = provider(provider_name)["token_file"]
    local_exists = token_file.exists()
    local_tokens = None
    if local_exists:
        try:
            local_tokens = json.loads(token_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not read local token cache for %s: %s", provider_name, exc)
    remote_tokens = await load_tokens_remote(provider_name)
    tokens = local_tokens if isinstance(local_tokens, dict) and local_tokens.get("access_token") else remote_tokens
    expires_at = _expires_at_of(tokens)
    expires_in_seconds = None
    is_expired = None
    if expires_at is not None:
        expires_in_seconds = int(expires_at - time.time())
        is_expired = expires_in_seconds <= 0
    return {
        "ok": True,
        "provider": provider_name,
        "token_store_url_configured": bool(token_store_url()),
        "local_token_exists": local_exists,
        "remote_token_exists": bool(remote_tokens and remote_tokens.get("access_token")),
        "expires_at": expires_at,
        "expires_in_seconds": expires_in_seconds,
        "is_expired": is_expired,
        "last_refresh_error": LAST_REFRESH_ERROR.get(provider_name),
    }


@app.get("/debug/{provider_name}/remote_token")
async def remote_token(provider_name: str):
    provider(provider_name)
    tokens = await load_tokens_remote(provider_name)
    if not tokens:
        return {"ok": False, "provider": provider_name, "message": "No remote token found"}
    return {"ok": True, "provider": provider_name, "has_access_token": bool(tokens.get("access_token")), "has_refresh_token": bool(tokens.get("refresh_token"))}


@app.get("/debug/{provider_name}/oauth_config")
def oauth_config(provider_name: str):
    p = provider(provider_name)
    return {"ok": True, "provider": provider_name, "auth_url": p["auth"], "token_url": p["token"], "api_url": p["api"], "client_id_configured": bool(os.getenv(p["client_id"])), "redirect_uri": os.getenv(p["redirect_uri"])}


@app.get("/debug/{provider_name}/token_store_roundtrip")
@app.post("/debug/{provider_name}/token_store_roundtrip")
async def token_store_roundtrip(provider_name: str):
    provider(provider_name)
    test_tokens = {"access_token": "test-access-token", "refresh_token": "test-refresh-token"}
    saved = await save_tokens_remote(provider_name + "_test", test_tokens)
    loaded = await load_tokens_remote(provider_name + "_test")
    return {"ok": bool(saved and loaded and loaded.get("access_token") == "test-access-token"), "provider": provider_name, "saved": saved}


class CandidateRow(BaseModel):
    date_added: Optional[str] = None
    source: str = "HH"
    vacancy: Optional[str] = None
    candidate_name: Optional[str] = None
    location: Optional[str] = None
    experience: Optional[str] = None
    skills: Optional[str] = None
    gpt_score: Optional[int] = None
    status: Optional[str] = None
    recruiter_comment: Optional[str] = None
    resume_link: Optional[str] = None
    suggested_reply: Optional[str] = None
    gpt_summary: Optional[str] = None


@app.post("/sheets/save_candidate")
async def save_candidate(row: CandidateRow):
    data = await apps_script_action("save_candidate", row.model_dump())
    return {"ok": True, "saved": bool(isinstance(data, dict) and data.get("saved") is True), "apps_script_response": data}


@app.get("/{provider_name}/negotiations/{nid}/messages")
async def negotiation_messages(provider_name: str, nid: str, page: int = 0, per_page: int = 20):
    provider(provider_name)
    return await api_request(provider_name, "GET", f"/negotiations/{nid}/messages", params={"page": page, "per_page": per_page})


@app.get("/hh/employer/negotiations/{nid}/messages")
async def hh_employer_negotiation_messages(nid: str, page: int = 0, per_page: int = 20):
    return await negotiation_messages("hh", nid=nid, page=page, per_page=per_page)


@app.get("/rabota/employer/negotiations/{nid}/messages")
async def rabota_employer_negotiation_messages(nid: str, page: int = 0, per_page: int = 20):
    return await negotiation_messages("rabota", nid=nid, page=page, per_page=per_page)


class MessageBody(BaseModel):
    message: str


@app.post("/{provider_name}/negotiations/{nid}/messages")
async def send_negotiation_message(provider_name: str, nid: str, body: MessageBody):
    """Send a message. Only call when user explicitly requests."""
    provider(provider_name)
    return await api_request(provider_name, "POST", f"/negotiations/{nid}/messages", data={"message": body.message})


@app.post("/hh/employer/negotiations/{nid}/messages")
async def hh_send_negotiation_message(nid: str, body: MessageBody):
    return await send_negotiation_message("hh", nid=nid, body=body)


@app.post("/rabota/employer/negotiations/{nid}/messages")
async def rabota_send_negotiation_message(nid: str, body: MessageBody):
    return await send_negotiation_message("rabota", nid=nid, body=body)


class NegotiationActionBody(BaseModel):
    action: str
    message: Optional[str] = None


@app.post("/{provider_name}/negotiations/{nid}/change_state")
async def change_negotiation_state(provider_name: str, nid: str, body: NegotiationActionBody):
    """Change the employer state of a response/negotiation.
    action examples: discard_by_employer (reject), consider, phone_interview, interview,
    assessment, offer, hired, discard_no_interaction, discard_vacancy_closed.
    Calls hh API: PUT /negotiations/{action}/{nid}. Only call when user explicitly requests."""
    provider(provider_name)
    data = {"message": body.message} if body.message else None
    return await api_request(provider_name, "PUT", f"/negotiations/{body.action}/{nid}", data=data)


@app.post("/hh/employer/negotiations/{nid}/change_state")
async def hh_change_negotiation_state(nid: str, body: NegotiationActionBody):
    return await change_negotiation_state("hh", nid=nid, body=body)


@app.post("/rabota/employer/negotiations/{nid}/change_state")
async def rabota_change_negotiation_state(nid: str, body: NegotiationActionBody):
    return await change_negotiation_state("rabota", nid=nid, body=body)
