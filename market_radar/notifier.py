"""iPhone Bark push notification client."""

from urllib.parse import urlsplit

import httpx


def normalize_bark_url(raw_url: str) -> tuple[str, str]:
    """Return (endpoint, device_key) from a Bark URL like https://api.day.app/<key>."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("尚未配置 Bark 推送地址")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Bark 地址必须是 http:// 或 https:// 开头")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        raise ValueError("Bark 地址末尾缺少设备 Key，例如 https://api.day.app/你的Key")
    device_key = parts[-1]
    base_parts = parts[:-1]
    base_path = ("/" + "/".join(base_parts)) if base_parts else ""
    endpoint = f"{parsed.scheme}://{parsed.netloc}{base_path}/push"
    return endpoint, device_key


class BarkNotifier:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def send(
        self,
        bark_url: str,
        *,
        title: str,
        body: str,
        group: str = "行情雷达",
        level: str = "active",
        sound: str = "minuet",
        icon: str = "",
    ) -> dict:
        endpoint, device_key = normalize_bark_url(bark_url)
        payload = {
            "device_key": device_key,
            "title": title,
            "body": body,
            "group": group,
            "level": level,
        }
        if sound:
            payload["sound"] = sound
        if icon:
            payload["icon"] = icon
        resp = await self.client.post(endpoint, json=payload, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("code") not in (None, 200):
            raise ValueError(f"Bark 返回异常: {data.get('message') or data.get('code')}")
        return data if isinstance(data, dict) else {"code": 200}
