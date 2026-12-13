from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy import text

from .media_config import media_config
from .mw.tenant import integration_access_mode, is_self_service_hostname, managed_storefront_hostname, verified_domains


def media_prefix(tenant_id: str) -> str:
    return f"tenants/{tenant_id.encode().hex()}/"


def lock_media_store(session, tenant_id: str | None) -> None:
    scope = tenant_id if integration_access_mode() == "saas" else ""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"1sell:media:{scope}",
    })


def owns_media_key(key: str, tenant_id: str) -> bool:
    parts = key.split("/")
    if any(part in {"", ".", ".."} or "\\" in part or "\x00" in part for part in parts):
        return False

    root = Path(media_config.local_path).resolve()
    if integration_access_mode() == "saas":
        prefix = media_prefix(tenant_id)
        if not tenant_id or not key.startswith(prefix) or key == prefix:
            return False
        allowed_root = root / prefix
    else:
        allowed_root = root

    if media_config.is_local_backend():
        return (root / key).resolve().is_relative_to(allowed_root)
    return True


def media_public_url(key: str, tenant_id: str) -> str:
    if integration_access_mode() == "on-prem":
        return f"{media_config.base_url.rstrip('/')}/{key}"
    hostname = next((domain for domain, owner in verified_domains().items() if owner == tenant_id), None)
    if hostname is None:
        from .db import session_scope

        with session_scope(tenant_id=tenant_id) as session:
            hostname = managed_storefront_hostname(session, tenant_id)
    if hostname is None:
        raise ValueError("Store has no verified media domain")
    return f"https://{hostname}/media/{key}"


def managed_media_key(url: str) -> str | None:
    target = urlsplit(url)
    base = urlsplit(media_config.base_url)
    if not target.scheme and not target.netloc:
        prefix = "/media/"
    elif (target.scheme, target.netloc) == (base.scheme, base.netloc):
        prefix = base.path.rstrip("/") + "/"
    elif integration_access_mode() == "saas" and target.hostname and (
        target.hostname in verified_domains() or is_self_service_hostname(target.hostname)
    ):
        prefix = "/media/"
    else:
        return None
    if target.path.startswith(prefix):
        return unquote(target.path.removeprefix(prefix))
    return None


def retained_media_key(url: str, tenant_id: str | None) -> str | None:
    key = managed_media_key(url)
    if key is not None or not tenant_id or integration_access_mode() != "saas":
        return key
    target = urlsplit(url)
    if target.scheme in {"http", "https"} and target.netloc and target.path.startswith("/media/"):
        previous_key = unquote(target.path.removeprefix("/media/"))
        if owns_media_key(previous_key, tenant_id):
            return previous_key
    return None


def validate_managed_media(urls: list[str] | None, tenant_id: str) -> None:
    if integration_access_mode() == "on-prem":
        return
    for url in urls or []:
        if not isinstance(url, str):
            raise ValueError("Invalid media URL")
        key = managed_media_key(url)
        if key is not None and not owns_media_key(key, tenant_id):
            raise ValueError("Media does not belong to the store")
