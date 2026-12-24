"""Optional Discord Components V2 + GenUI Allowlist plugin (Standalone mode only)."""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import ssl
import time
import urllib.error
import urllib.request
import uuid

from worker.guards import redact_secrets

# 6-component GenUI Allowlist (arbitrary HTML/JS from LLMs is rejected).
ALLOWED_GENUI_COMPONENTS = frozenset({"Header", "Metrics", "Buttons", "Gallery", "Diff", "Modal"})


def validate_genui_tree(blocks: list[dict]) -> list[dict]:
    """Validate a GenUI block list against the 6 allowlisted component types."""
    if not isinstance(blocks, list):
        raise ValueError("GenUI layout must be a list of component blocks")
    cleaned = []
    for b in blocks:
        if not isinstance(b, dict):
            raise ValueError("each GenUI block must be an object")
        kind = b.get("component")
        if kind not in ALLOWED_GENUI_COMPONENTS:
            raise ValueError(f"disallowed GenUI component: {kind!r}")
        raw = json.dumps(b)
        if "<script" in raw.lower() or "javascript:" in raw.lower():
            raise ValueError("raw script payload is prohibited in GenUI blocks")
        cleaned.append(b)
    return cleaned


class ActionSigner:
    """HMAC-SHA256 signed action_id with expiry and single-use anti-replay cache."""

    def __init__(self, secret: str):
        self.secret = secret
        self.used_nonces: dict[str, float] = {}

    def sign(self, task_id: str, actor: str, action: str, ttl_s: int = 900, nonce: str | None = None) -> str:
        exp = int(time.time()) + ttl_s
        nonce = nonce or hashlib.sha256(f"{task_id}:{time.time_ns()}".encode()).hexdigest()[:12]
        payload = f"{task_id}|{actor}|{action}|{exp}|{nonce}"
        sig = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:16]
        return f"{payload}|{sig}"

    def verify(self, token: str, expected_actor: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        parts = token.split("|")
        if len(parts) != 6:
            raise ValueError("malformed signed action_id")
        task_id, actor, action, exp_s, nonce, sig = parts
        exp = int(exp_s)
        if actor != expected_actor:
            raise PermissionError("actor mismatch on signed action_id")
        if now > exp:
            raise PermissionError("signed action_id expired")
        payload = f"{task_id}|{actor}|{action}|{exp_s}|{nonce}"
        want = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:16]
        if not hmac.compare_digest(sig, want):
            raise PermissionError("invalid action signature")
        if nonce in self.used_nonces:
            raise PermissionError("action replay rejected")
        self.used_nonces[nonce] = exp
        return {"task_id": task_id, "actor": actor, "action": action, "exp": exp}


def _safe(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    return redact_secrets(text, extra_secrets)


def build_task_card(task_id: str, repo: str, branch: str, state: str, extra_secrets=()) -> dict:
    return {
        "card_type": "task",
        "genui": validate_genui_tree([
            {"component": "Header", "title": f"Task {task_id}", "subtitle": f"{repo} · {branch}", "status": state},
        ]),
        "components": [{"type": 1, "components": [{"type": 2, "style": 1, "label": "View Status", "custom_id": f"status:{task_id}"}]}],
    }


def build_progress_card(task_id: str, step: int, total: int, message: str, extra_secrets=()) -> dict:
    return {
        "card_type": "progress",
        "edit_in_place": True,
        "genui": validate_genui_tree([
            {"component": "Header", "title": f"Progress {task_id}", "status": f"{step}/{total}"},
            {"component": "Metrics", "items": [{"label": "Step", "value": f"{step}/{total}"}, {"label": "Detail", "value": _safe(message, extra_secrets)}]},
        ]),
    }


def build_approval_card(task_id: str, summary: str, approve_id: str, reject_id: str, extra_secrets=()) -> dict:
    return {
        "card_type": "approval",
        "genui": validate_genui_tree([
            {"component": "Header", "title": f"Approval Required · {task_id}", "status": "waiting_approval"},
            {"component": "Diff", "summary": _safe(summary, extra_secrets)},
            {"component": "Buttons", "actions": [{"label": "Approve", "id": approve_id}, {"label": "Reject", "id": reject_id}]},
        ]),
        "components": [{
            "type": 1,
            "components": [
                {"type": 2, "style": 3, "label": "Approve", "custom_id": approve_id},
                {"type": 2, "style": 4, "label": "Reject", "custom_id": reject_id},
            ],
        }],
    }


def build_qr_stream_card(run_id: str, watch_url: str, ttl_s: int, qr_attachment_name: str = "stream_qr.png") -> dict:
    return {
        "card_type": "qr_stream",
        "private_only": True,
        "genui": validate_genui_tree([
            {"component": "Header", "title": f"Live Test Stream · {run_id}", "status": f"Ticket TTL {ttl_s}s"},
            {"component": "Gallery", "images": [{"name": qr_attachment_name, "caption": "Quét QR trên ĐT để xem (Read-Only)"}]},
            {"component": "Buttons", "actions": [{"label": "Open Desktop Viewer", "url": watch_url}]},
        ]),
    }


def build_uat_evidence_card(run_id: str, uat_mode: str, needs_native: bool, screenshots: list[str], extra_secrets=()) -> dict:
    return {
        "card_type": "uat_evidence",
        "genui": validate_genui_tree([
            {"component": "Header", "title": f"UAT Evidence · {run_id}", "status": uat_mode},
            {"component": "Metrics", "items": [{"label": "Mode", "value": uat_mode}, {"label": "Native Check", "value": "Required" if needs_native else "Optional"}]},
            {"component": "Gallery", "images": [{"path": _safe(p, extra_secrets)} for p in screenshots]},
        ]),
    }


def build_alert_card(run_id: str, reason: str, annotated_png: str | None = None, extra_secrets=()) -> dict:
    blocks = [
        {"component": "Header", "title": f"Alert / Blocker · {run_id}", "status": "failed"},
        {"component": "Metrics", "items": [{"label": "Reason", "value": _safe(reason, extra_secrets)}]},
    ]
    if annotated_png:
        blocks.append({"component": "Gallery", "images": [{"path": annotated_png, "caption": "Auto-annotated failure frame"}]})
    return {"card_type": "alert", "genui": validate_genui_tree(blocks)}


class DiscordStandalonePlugin:
    """Sends Discord Components V2 messages ONLY in `--mode standalone`."""

    def __init__(self, mode: str = "attached", webhook_url: str | None = None, extra_secrets=()):
        self.mode = mode
        self.webhook_url = webhook_url
        self.extra_secrets = tuple(extra_secrets)

    def enabled(self) -> bool:
        return self.mode == "standalone" and bool(self.webhook_url)

    def format_payload(self, card: dict) -> dict | None:
        if self.mode == "attached":
            return None  # Control Plane (`agent-pool`) owns notifications in attached mode.
        return {"card": card}

    def send(self, card: dict, files: list[str] | None = None, timeout_s: float = 15.0) -> dict | None:
        if not self.enabled():
            return None
        return send_webhook(
            self.webhook_url,  # type: ignore[arg-type]
            card,
            files=files,
            extra_secrets=self.extra_secrets,
            timeout_s=timeout_s,
        )


def _embed_color(card: dict, status: str = "") -> int:
    ct = card.get("card_type", "")
    st = status.lower()
    if ct == "alert" or "fail" in st or "error" in st:
        return 0xE5484D
    if ct == "approval" or "wait" in st:
        return 0xF5A623
    if "succ" in st or st in ("ok", "online"):
        return 0x30A46C
    return 0x0070F3


def card_to_discord_payload(card: dict, extra_secrets=()) -> dict:
    """Convert a validated GenUI card dict into Discord REST API v10 payload JSON."""
    blocks = card.get("genui") or []
    validate_genui_tree(blocks)

    title = card.get("card_type", "remote-worker").replace("_", " ").title()
    desc_lines: list[str] = []
    fields: list[dict] = []
    status_val = ""
    image_ref: str | None = None
    link_buttons: list[dict] = []

    for b in blocks:
        kind = b.get("component")
        if kind == "Header":
            title = _safe(str(b.get("title", title)), extra_secrets)
            sub = b.get("subtitle")
            st = b.get("status")
            if sub:
                desc_lines.append(_safe(str(sub), extra_secrets))
            if st:
                status_val = _safe(str(st), extra_secrets)
                fields.append({"name": "Status", "value": status_val, "inline": True})
        elif kind == "Metrics":
            for item in b.get("items") or []:
                name = _safe(str(item.get("label", "Metric")), extra_secrets)[:256]
                val = _safe(str(item.get("value", "")), extra_secrets)[:1024] or "-"
                fields.append({"name": name, "value": val, "inline": len(val) <= 48})
        elif kind == "Diff":
            summary = _safe(str(b.get("summary", "")), extra_secrets)
            if summary:
                desc_lines.append(f"```\n{summary[:1500]}\n```")
        elif kind == "Gallery":
            for img in b.get("images") or []:
                cap = _safe(str(img.get("caption", "")), extra_secrets)
                name = img.get("name") or (os.path.basename(img["path"]) if img.get("path") else None)
                if name and not image_ref:
                    image_ref = f"attachment://{name}"
                if cap or name:
                    desc_lines.append(f"{cap}: `{name}`" if cap and name else (cap or f"`{name}`"))
        elif kind == "Buttons":
            for act in b.get("actions") or []:
                if act.get("url"):
                    link_buttons.append(
                        {"type": 2, "style": 5, "label": str(act.get("label", "Open"))[:80], "url": act["url"]}
                    )

    embed: dict = {
        "title": title[:256],
        "color": _embed_color(card, status_val),
    }
    if desc_lines:
        embed["description"] = "\n".join(desc_lines)[:4096]
    if fields:
        embed["fields"] = fields[:25]
    if image_ref:
        embed["image"] = {"url": image_ref}

    payload: dict = {"embeds": [embed]}
    if card.get("components"):
        payload["components"] = card["components"]
    elif link_buttons:
        payload["components"] = [{"type": 1, "components": link_buttons[:5]}]
    return payload


def build_multipart_payload(payload: dict, file_paths: list[str] | None = None) -> tuple[bytes, str]:
    """Encode Discord `payload_json` + binary `files[i]` parts as pure-stdlib multipart/form-data."""
    boundary = f"----remoteworker-{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    def _add_part(headers: str, data: bytes):
        chunks.append(f"--{boundary}\r\n{headers}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")

    json_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    _add_part(
        'Content-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json',
        json_bytes,
    )

    for idx, path in enumerate(file_paths or ()):
        if not os.path.isfile(path):
            raise FileNotFoundError(f"attachment not found: {path}")
        fname = os.path.basename(path)
        mime, _ = mimetypes.guess_type(fname)
        with open(path, "rb") as f:
            raw = f.read()
        _add_part(
            f'Content-Disposition: form-data; name="files[{idx}]"; filename="{fname}"\r\n'
            f"Content-Type: {mime or 'application/octet-stream'}",
            raw,
        )

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def build_ssl_context() -> ssl.SSLContext:
    """Create a strict TLS context using system CA bundles when Python lacks a default cafile."""
    candidates = [
        os.environ.get("SSL_CERT_FILE") or "",
        ssl.get_default_verify_paths().cafile or "",
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            ctx = ssl.create_default_context(cafile=path)
            ctx.verify_mode = ssl.CERT_REQUIRED
            return ctx
    ctx = ssl.create_default_context()
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _http_json_request(
    url: str,
    method: str,
    payload: dict,
    headers: dict[str, str] | None = None,
    files: list[str] | None = None,
    timeout_s: float = 15.0,
    extra_secrets=(),
) -> dict:
    req_headers = {
        "User-Agent": "remote-worker (https://github.com/remote-worker, 0.2.0)",
        **(headers or {}),
    }
    if files:
        body, content_type = build_multipart_payload(payload, files)
        req_headers["Content-Type"] = content_type
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    ctx = build_ssl_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {"ok": True, "status": resp.status}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace").strip()
        e.close()
        raise RuntimeError(f"Discord HTTP {e.code}: {_safe(err_body[:500], extra_secrets)}") from None


def send_webhook(
    webhook_url: str,
    card: dict,
    files: list[str] | None = None,
    extra_secrets=(),
    timeout_s: float = 15.0,
) -> dict:
    """Send a validated GenUI card (and optional PNG attachments) to a Discord webhook URL."""
    if not webhook_url or not webhook_url.startswith(("https://", "http://")):
        raise ValueError("invalid Discord webhook URL")
    payload = card_to_discord_payload(card, extra_secrets=extra_secrets)
    return _http_json_request(webhook_url, "POST", payload, files=files, timeout_s=timeout_s)


class DiscordRestClient:
    """Minimal stdlib Discord REST API v10 client for outbound bot messaging."""

    def __init__(
        self,
        bot_token: str,
        extra_secrets=(),
        timeout_s: float = 15.0,
        api_base: str = "https://discord.com/api/v10",
    ):
        tok = (bot_token or "").strip()
        if not tok:
            raise ValueError("DISCORD_BOT_TOKEN is required")
        self.bot_token = tok
        self.extra_secrets = tuple(dict.fromkeys((*extra_secrets, tok)))
        self.timeout_s = timeout_s
        self.api_base = api_base.rstrip("/")

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bot {self.bot_token}",
            "User-Agent": "remote-worker (https://github.com/remote-worker, 0.2.0)",
        }

    def get_gateway_url(self) -> str:
        url = f"{self.api_base}/gateway/bot"
        req = urllib.request.Request(
            url,
            headers=self._auth_headers(),
            method="GET",
        )
        ctx = build_ssl_context() if url.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=self.timeout_s, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        base = data.get("url") or "wss://gateway.discord.gg"
        return f"{base.rstrip('/')}/?v=10&encoding=json"

    def send_message(self, channel_id: str, card: dict, files: list[str] | None = None) -> dict:
        payload = card_to_discord_payload(card, extra_secrets=self.extra_secrets)
        return self.send_raw_payload(channel_id, payload, files=files)

    def edit_message(self, channel_id: str, message_id: str, card: dict) -> dict:
        payload = card_to_discord_payload(card, extra_secrets=self.extra_secrets)
        return self.edit_raw_payload(channel_id, message_id, payload)

    def send_raw_payload(
        self,
        channel_id: str,
        payload: dict,
        files: list[str] | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        return _http_json_request(
            f"{self.api_base}/channels/{channel_id}/messages",
            "POST",
            payload,
            headers=self._auth_headers(),
            files=files,
            timeout_s=self.timeout_s if timeout_s is None else float(timeout_s),
            extra_secrets=self.extra_secrets,
        )

    def edit_raw_payload(self, channel_id: str, message_id: str, payload: dict) -> dict:
        return _http_json_request(
            f"{self.api_base}/channels/{channel_id}/messages/{message_id}",
            "PATCH",
            payload,
            headers=self._auth_headers(),
            timeout_s=self.timeout_s,
            extra_secrets=self.extra_secrets,
        )

    def respond_interaction(
        self,
        interaction_id: str,
        interaction_token: str,
        response_type: int,
        data: dict | None = None,
    ) -> dict:
        body: dict = {"type": int(response_type)}
        if data is not None:
            body["data"] = data
        return _http_json_request(
            f"{self.api_base}/interactions/{interaction_id}/{interaction_token}/callback",
            "POST",
            body,
            headers=self._auth_headers(),
            timeout_s=self.timeout_s,
            extra_secrets=self.extra_secrets,
        )

    def delete_message(self, channel_id: str, message_id: str) -> dict:
        url = f"{self.api_base}/channels/{channel_id}/messages/{message_id}"
        req = urllib.request.Request(url, headers=self._auth_headers(), method="DELETE")
        ctx = build_ssl_context() if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s, context=ctx) as resp:
                return {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace").strip()
            e.close()
            raise RuntimeError(f"Discord HTTP {e.code}: {_safe(err_body[:300], self.extra_secrets)}") from None

    def react(self, channel_id: str, message_id: str, emoji: str, add: bool = True) -> dict:
        """Add (or remove) the bot's own reaction on a message."""
        from urllib.parse import quote

        url = f"{self.api_base}/channels/{channel_id}/messages/{message_id}/reactions/{quote(emoji)}/@me"
        headers = {**self._auth_headers(), "Content-Length": "0"}
        req = urllib.request.Request(url, data=b"" if add else None, headers=headers, method="PUT" if add else "DELETE")
        ctx = build_ssl_context() if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s, context=ctx) as resp:
                return {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace").strip()
            e.close()
            raise RuntimeError(f"Discord HTTP {e.code}: {_safe(err_body[:300], self.extra_secrets)}") from None

    def pin_message(self, channel_id: str, message_id: str) -> dict:
        url = f"{self.api_base}/channels/{channel_id}/pins/{message_id}"
        headers = {**self._auth_headers(), "Content-Length": "0"}
        req = urllib.request.Request(url, data=b"", headers=headers, method="PUT")
        ctx = build_ssl_context() if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s, context=ctx) as resp:
                return {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace").strip()
            e.close()
            raise RuntimeError(f"Discord HTTP {e.code}: {_safe(err_body[:500], self.extra_secrets)}") from None

    def unpin_message(self, channel_id: str, message_id: str) -> dict:
        url = f"{self.api_base}/channels/{channel_id}/pins/{message_id}"
        req = urllib.request.Request(url, headers=self._auth_headers(), method="DELETE")
        ctx = build_ssl_context() if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s, context=ctx) as resp:
                return {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace").strip()
            e.close()
            raise RuntimeError(f"Discord HTTP {e.code}: {_safe(err_body[:300], self.extra_secrets)}") from None

    def start_thread(self, channel_id: str, message_id: str, name: str, archive_min: int = 1440) -> dict:
        """A public thread on a message (the task's status message); returns the thread channel."""
        return _http_json_request(
            f"{self.api_base}/channels/{channel_id}/messages/{message_id}/threads",
            "POST",
            {"name": name[:100], "auto_archive_duration": archive_min},
            headers=self._auth_headers(),
            timeout_s=self.timeout_s,
            extra_secrets=self.extra_secrets,
        )


IS_COMPONENTS_V2 = 1 << 15  # 32768


def generate_demo_ui_assets(out_dir: str) -> dict:
    """Create synthetic mobile screenshot, auto-annotated bug pair, and QR matrix card via Pillow."""
    from PIL import Image, ImageDraw
    from worker.annotate import annotate_bug_screenshot

    os.makedirs(out_dir, exist_ok=True)
    raw_src = os.path.join(out_dir, "demo_login_src.png")

    # Synthetic mobile UI frame (390x520)
    w, h = 390, 520
    im = Image.new("RGB", (w, h), (15, 17, 23))
    d = ImageDraw.Draw(im)
    # Status bar & header
    d.rectangle([0, 0, w, 34], fill=(22, 26, 36))
    d.text((16, 11), "09:41", fill=(220, 225, 235))
    d.text((318, 11), "5G 100%", fill=(180, 190, 210))
    d.text((24, 58), "Welcome back", fill=(245, 247, 250))
    d.text((24, 82), "Sign in to continue to workspace", fill=(140, 150, 170))
    # Card surface
    d.rounded_rectangle([20, 120, w - 20, 410], radius=14, fill=(24, 28, 38), outline=(45, 52, 68), width=2)
    # Email input
    d.text((38, 142), "Email", fill=(170, 180, 200))
    d.rounded_rectangle([38, 164, w - 38, 206], radius=8, fill=(14, 16, 22), outline=(65, 76, 98), width=2)
    d.text((52, 179), "dev@example.test", fill=(225, 230, 240))
    # Password input
    d.text((38, 226), "Password", fill=(170, 180, 200))
    d.rounded_rectangle([38, 248, w - 38, 290], radius=8, fill=(14, 16, 22), outline=(65, 76, 98), width=2)
    d.text((52, 263), "••••••••••••", fill=(225, 230, 240))
    # Overflow / misaligned primary button (visual bug target)
    d.rounded_rectangle([38, 326, w - 26, 374], radius=10, fill=(37, 99, 235))
    d.text((130, 344), "Confirm Sign In  ->", fill=(255, 255, 255))
    # Footer hint
    d.text((88, 444), "Flutter Linux · Xvfb (simulated-linux)", fill=(110, 120, 140))
    im.save(raw_src, "PNG")

    report = annotate_bug_screenshot(
        raw_png_path=raw_src,
        out_dir=out_dir,
        bug_id="demo_bug",
        label="RenderFlex overflow (12px) on Confirm button",
        bbox=(38, 326, w - 26, 374),
        exception_text="A RenderFlex overflowed by 12 pixels on the right.",
        profile="iphone15",
        uat_mode="simulated-linux",
    )
    raw_path = report["artifacts"][0]["path"]
    ann_path = report["artifacts"][1]["path"]

    # Deterministic synthetic QR-style matrix image (240x240)
    qr_path = os.path.join(out_dir, "demo_stream_qr.png")
    modules = 21
    cell = 8
    pad = 24
    size = modules * cell + pad * 2
    qr = Image.new("RGB", (size, size), (255, 255, 255))
    qd = ImageDraw.Draw(qr)

    def _finder(mx: int, my: int):
        x0, y0 = pad + mx * cell, pad + my * cell
        qd.rectangle([x0, y0, x0 + 7 * cell - 1, y0 + 7 * cell - 1], fill=(15, 17, 23))
        qd.rectangle([x0 + cell, y0 + cell, x0 + 6 * cell - 1, y0 + 6 * cell - 1], fill=(255, 255, 255))
        qd.rectangle([x0 + 2 * cell, y0 + 2 * cell, x0 + 5 * cell - 1, y0 + 5 * cell - 1], fill=(15, 17, 23))

    _finder(0, 0)
    _finder(modules - 7, 0)
    _finder(0, modules - 7)
    seed = hashlib.sha256(b"remote-worker-demo-stream-qr").digest()
    for y in range(modules):
        for x in range(modules):
            in_tl = x < 8 and y < 8
            in_tr = x >= modules - 8 and y < 8
            in_bl = x < 8 and y >= modules - 8
            if in_tl or in_tr or in_bl:
                continue
            bit = (seed[(x * 7 + y * 13) % len(seed)] >> ((x + y) % 8)) & 1
            if bit:
                x0, y0 = pad + x * cell, pad + y * cell
                qd.rectangle([x0, y0, x0 + cell - 1, y0 + cell - 1], fill=(15, 17, 23))
    qd.text((pad, size - 16), "DEMO QR (synthetic)", fill=(90, 100, 120))
    qr.save(qr_path, "PNG")

    return {"raw_path": raw_path, "ann_path": ann_path, "qr_path": qr_path}


def build_progress_stage_card(task_id: str, pct: int, stage_idx: int) -> dict:
    """Build a rich embed progress card with Unicode bar and 4-stage pipeline checklist."""
    pct = max(0, min(100, int(pct)))
    filled = round(pct / 10)
    bar = "█" * filled + "░" * (10 - filled)
    stages = ("pub_get", "analyze", "unit_test", "uat_linux")
    lines = []
    for i, name in enumerate(stages):
        if pct >= 100 or i < stage_idx:
            mark = "[x]"
        elif i == stage_idx:
            mark = "[>]"
        else:
            mark = "[ ]"
        lines.append(f"`{mark}` {name}")
    status = "succeeded" if pct >= 100 else f"running ({pct}%)"
    return {
        "card_type": "progress",
        "edit_in_place": True,
        "genui": validate_genui_tree(
            [
                {
                    "component": "Header",
                    "title": f"SDLC Pipeline · {task_id}",
                    "subtitle": f"`{bar}` **{pct}%**",
                    "status": status,
                },
                {
                    "component": "Metrics",
                    "items": [
                        {"label": "Repo / Branch", "value": "`org/demo-app` · `feat/login-ui`"},
                        {"label": "UAT Mode", "value": "`simulated-linux`"},
                        {"label": "Stages", "value": "\n".join(lines)},
                    ],
                },
            ]
        ),
    }


def build_v2_uat_dashboard(
    raw_png_name: str,
    ann_png_name: str,
    approve_id: str,
    reject_id: str,
) -> dict:
    """Build a Discord Components V2 UAT Dashboard with MediaGallery, Select, Buttons, and Modal trigger."""
    return {
        "flags": IS_COMPONENTS_V2,
        "components": [
            {
                "type": 17,
                "accent_color": 0xE5484D,
                "components": [
                    {
                        "type": 9,
                        "components": [
                            {
                                "type": 10,
                                "content": (
                                    "## UAT Evidence · `demo-ui-01`\n"
                                    "**Repo:** `org/demo-app` · **Branch:** `feat/login-ui`\n"
                                    "**Mode:** `simulated-linux` · **Native Validation:** Required (`ios/`, `pubspec.lock`)"
                                ),
                            }
                        ],
                        "accessory": {
                            "type": 2,
                            "style": 2,
                            "label": "Native Check",
                            "custom_id": "demo:native",
                        },
                    },
                    {"type": 14, "divider": True, "spacing": 1},
                    {
                        "type": 12,
                        "items": [
                            {
                                "media": {"url": f"attachment://{raw_png_name}"},
                                "description": "Before / Raw capture (iphone15 profile)",
                            },
                            {
                                "media": {"url": f"attachment://{ann_png_name}"},
                                "description": "Auto-annotated bug callout [1]",
                            },
                        ],
                    },
                    {"type": 14, "divider": True, "spacing": 1},
                    {
                        "type": 10,
                        "content": (
                            "```diff\n"
                            "- RenderFlex overflowed by 12 pixels on the right.\n"
                            "+ Wrap Confirm button label in Flexible(overflow: TextOverflow.ellipsis)\n"
                            "```"
                        ),
                    },
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 3,
                                "custom_id": "demo:preset_select",
                                "placeholder": "Choose preset to re-run...",
                                "options": [
                                    {"label": "flutter_test", "value": "flutter_test", "description": "Run unit & widget tests"},
                                    {"label": "flutter_analyze", "value": "flutter_analyze", "description": "Run dart analyze"},
                                    {"label": "flutter_build_linux", "value": "flutter_build_linux", "description": "Build debug Linux bundle"},
                                    {"label": "pytest", "value": "pytest", "description": "Run Python test suite"},
                                ],
                            }
                        ],
                    },
                    {
                        "type": 1,
                        "components": [
                            {"type": 2, "style": 3, "label": "Approve & Push", "custom_id": approve_id},
                            {"type": 2, "style": 4, "label": "Reject", "custom_id": reject_id},
                            {"type": 2, "style": 2, "label": "Add Note", "custom_id": "demo:modal"},
                            {"type": 2, "style": 5, "label": "Viewer Docs", "url": "https://github.com"},
                        ],
                    },
                ],
            }
        ],
    }


def build_v2_stream_card(qr_png_name: str, run_id: str, ttl_s: int = 900) -> dict:
    """Build a Discord Components V2 Live Stream card with Thumbnail QR preview and Lease controls."""
    return {
        "flags": IS_COMPONENTS_V2,
        "components": [
            {
                "type": 17,
                "accent_color": 0x0070F3,
                "components": [
                    {
                        "type": 9,
                        "components": [
                            {
                                "type": 10,
                                "content": (
                                    f"## Live Device Stream · `{run_id}`\n"
                                    "**Viewer Modes:** Mobile translucent HUD (`<768px`) · Desktop Sideview (`>=768px`)\n"
                                    f"**Lease Lock:** `Read-Only (agent)` · **Ticket TTL:** `{ttl_s}s` (auto-revoke on exit)"
                                ),
                            }
                        ],
                        "accessory": {
                            "type": 11,
                            "media": {"url": f"attachment://{qr_png_name}"},
                            "description": "Synthetic demo QR code",
                        },
                    },
                    {"type": 14, "divider": True, "spacing": 1},
                    {
                        "type": 1,
                        "components": [
                            {"type": 2, "style": 1, "label": "Refresh Ticket", "custom_id": "demo:refresh"},
                            {"type": 2, "style": 2, "label": "Takeover Lease", "custom_id": "demo:lease"},
                            {"type": 2, "style": 4, "label": "Revoke Stream", "custom_id": "demo:revoke"},
                        ],
                    },
                ],
            }
        ],
    }


def build_v2_slow_task_report(
    task: dict,
    elapsed_s: int,
    log_tail: list[str],
    next_check_s: int | None = 90,
    extra_secrets=(),
) -> dict:
    """Build a Components V2 check-in or completion report card with redacted live log tail."""
    status = str(task.get("status", "running"))
    tid = _safe(str(task.get("task_id", "-")), extra_secrets)
    kind = _safe(str(task.get("kind", "-")), extra_secrets)
    pct = int(task.get("progress", 0) or 0)
    lbl = _safe(str(task.get("step_label", "")), extra_secrets)

    if status in ("queued", "running"):
        accent = 0xF5A623
        title = f"## Slow Task Check-In · `{tid}`"
        footer = f"-# Auto watchdog check-in · next report in ~{int(next_check_s or 90)}s if still running"
    elif status == "succeeded":
        accent = 0x30A46C
        title = f"## Task Finished · `{tid}`"
        footer = "-# Slow-task watchdog complete"
    else:
        accent = 0xE5484D
        title = f"## Task {status.title()} · `{tid}`"
        footer = "-# Slow-task watchdog complete — inspect redacted logs above"

    clean_lines = [_safe(str(ln), extra_secrets) for ln in (log_tail or [])[-15:]]
    raw_log = "\n".join(clean_lines) if clean_lines else "(no live log lines captured yet)"
    if len(raw_log) > 1500:
        raw_log = "..." + raw_log[-1497:]

    return {
        "flags": IS_COMPONENTS_V2,
        "components": [
            {
                "type": 17,
                "accent_color": accent,
                "components": [
                    {
                        "type": 10,
                        "content": (
                            f"{title}\n"
                            f"**Kind:** `{kind}` · **Status:** `{status}` ({pct}%) · **Elapsed:** `{int(elapsed_s)}s`\n"
                            f"**Step:** {lbl or '-'}"
                        ),
                    },
                    {"type": 14, "divider": True, "spacing": 1},
                    {
                        "type": 10,
                        "content": f"**Live Log Tail**\n```\n{raw_log}\n```",
                    },
                    {"type": 14, "divider": True, "spacing": 1},
                    {"type": 10, "content": footer},
                ],
            }
        ],
    }


def _normalize_worker_entry(entry: dict) -> dict:
    return {
        "worker_id": str(entry.get("worker_id") or "remote-worker"),
        "host": str(entry.get("host") or "-"),
        "provider": str(entry.get("provider") or "local"),
        "status": str(entry.get("status") or "online").lower(),
        "mem_used_mib": float(entry.get("mem_used_mib") or 0.0),
        "mem_total_mib": float(entry.get("mem_total_mib") or 0.0),
        "cpu_pct": float(entry.get("cpu_pct") or 0.0),
        "active_tasks": int(entry.get("active_tasks") or 0),
        "allowed_repos": list(entry.get("allowed_repos") or []),
        "android_info": entry.get("android_info") or {},
        "tasks": list(entry.get("tasks") or []),
    }


def build_v2_live_dashboard(
    health: dict | None = None,
    android_info: dict | None = None,
    tasks: list[dict] | None = None,
    updated_at: int | None = None,
    extra_secrets=(),
    workers: list[dict] | None = None,
    active_worker_id: str | None = None,
    page: int = 1,
    page_size: int = 5,
    dashboard_url: str | None = None,
) -> dict:
    """Build a pinned Components V2 real-time dashboard with Multi-Worker Tabs & Task Pagination."""
    import math

    ts = int(time.time() if updated_at is None else updated_at)
    if workers:
        wlist = [_normalize_worker_entry(w) for w in workers]
    else:
        h = health or {}
        active_cnt = int(h.get("active_tasks", 0) or 0)
        wlist = [
            _normalize_worker_entry(
                {
                    "worker_id": h.get("worker_id", "remote-worker"),
                    "host": h.get("host", "-"),
                    "provider": h.get("provider", "local"),
                    "status": "busy" if active_cnt > 0 else "online",
                    "mem_used_mib": h.get("mem_used_mib", 0.0),
                    "mem_total_mib": h.get("mem_total_mib", 0.0),
                    "cpu_pct": h.get("cpu_pct", 0.0),
                    "active_tasks": active_cnt,
                    "allowed_repos": h.get("allowed_repos") or [],
                    "android_info": android_info or {},
                    "tasks": tasks or [],
                }
            )
        ]

    active = next((w for w in wlist if w["worker_id"] == active_worker_id), wlist[0])
    worker_id = _safe(active["worker_id"], extra_secrets)
    host = _safe(active["host"], extra_secrets)
    provider = _safe(active["provider"], extra_secrets)
    mem_used = active["mem_used_mib"]
    mem_total = active["mem_total_mib"]
    mem_pct = (mem_used / mem_total * 100.0) if mem_total > 0 else 0.0
    filled = max(0, min(10, round(mem_pct / 10.0)))
    ram_bar = "█" * filled + "░" * (10 - filled)
    cpu_pct = active["cpu_pct"]
    active_tasks = active["active_tasks"]
    wstatus = active["status"]
    repos = ", ".join(f"`{r}`" for r in active["allowed_repos"]) or "none (default-deny)"

    if wstatus == "offline":
        accent = 0xE5484D
        state_lbl = "OFFLINE"
    elif wstatus == "resuming":
        accent = 0xF5A623
        state_lbl = "RESUMING"
    elif active_tasks > 0 or wstatus == "busy":
        accent = 0x0070F3
        state_lbl = f"BUSY ({active_tasks} running)"
    elif mem_pct >= 85.0:
        accent = 0xF5A623
        state_lbl = "HIGH RAM"
    else:
        accent = 0x30A46C
        state_lbl = "ONLINE"

    a_info = active["android_info"] or {}
    devices = a_info.get("devices") or []
    avds = a_info.get("avds") or []
    online_devs = [d["id"] for d in devices if d.get("state") == "device"]
    offline_devs = [d["id"] for d in devices if d.get("state") != "device"]
    if online_devs:
        emu_txt = f"online (`{', '.join(online_devs)}`)"
    elif offline_devs:
        emu_txt = f"booting/offline (`{', '.join(offline_devs)}`)"
    elif a_info:
        emu_txt = "stopped"
    else:
        emu_txt = "n/a"
    avd_txt = ", ".join(f"`{a}`" for a in avds) if avds else "none"
    flutter_txt = "ready" if a_info.get("flutter_bin") else ("missing" if a_info else "n/a")

    # Pagination
    p_size = max(1, min(10, int(page_size)))
    all_tasks = active["tasks"]
    total_tasks = len(all_tasks)
    total_pages = max(1, math.ceil(total_tasks / p_size))
    cur_page = max(1, min(total_pages, int(page)))
    start_idx = (cur_page - 1) * p_size
    page_tasks = all_tasks[start_idx : start_idx + p_size]

    task_lines: list[str] = []
    icon_map = {
        "succeeded": "[OK]",
        "failed": "[FAIL]",
        "running": "[RUN]",
        "queued": "[WAIT]",
        "cancelled": "[STOP]",
    }
    for t in page_tasks:
        st = str(t.get("status", "unknown"))
        icon = icon_map.get(st, "[?]")
        tid = _safe(str(t.get("task_id", "-")), extra_secrets)
        kind = _safe(str(t.get("kind", "-")), extra_secrets)
        pct = int(t.get("progress", 0) or 0)
        elapsed = int(t.get("elapsed_s", 0) or 0)
        lbl = _safe(str(t.get("step_label", "")), extra_secrets)[:50]
        dur_tag = f" · {elapsed}s" if elapsed > 0 else ""
        task_lines.append(f"- `{icon}` `{tid}` · `{kind}` ({pct}%{dur_tag}) — {lbl}")
    tasks_body = "\n".join(task_lines) if task_lines else "_No tasks recorded yet._"

    # Worker tabs (Buttons for <=5 workers, StringSelect for >5)
    children: list[dict] = []
    if len(wlist) <= 5:
        tab_buttons = []
        for w in wlist:
            wid = w["worker_id"]
            is_sel = wid == active["worker_id"]
            badge = f" ({w['active_tasks']})" if w["active_tasks"] > 0 else ""
            tab_buttons.append(
                {
                    "type": 2,
                    "style": 1 if is_sel else 2,
                    "label": f"{wid}{badge}"[:80],
                    "custom_id": f"dash:tab:{wid[:80]}",
                }
            )
        children.append({"type": 1, "components": tab_buttons})
    else:
        options = []
        for w in wlist[:25]:
            wid = w["worker_id"]
            options.append(
                {
                    "label": wid[:100],
                    "value": wid[:100],
                    "description": f"{w['status']} · {w['active_tasks']} running"[:100],
                    "default": wid == active["worker_id"],
                }
            )
        children.append(
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": "dash:tab_select",
                        "placeholder": "Select worker...",
                        "options": options,
                    }
                ],
            }
        )

    pg_buttons = [
        {
            "type": 2,
            "style": 2,
            "label": "Prev",
            "custom_id": f"dash:page:{active['worker_id'][:60]}:{cur_page - 1}",
            "disabled": cur_page <= 1,
        },
        {
            "type": 2,
            "style": 2,
            "label": f"Page {cur_page}/{total_pages}",
            "custom_id": "dash:page_info",
            "disabled": True,
        },
        {
            "type": 2,
            "style": 2,
            "label": "Next",
            "custom_id": f"dash:page:{active['worker_id'][:60]}:{cur_page + 1}",
            "disabled": cur_page >= total_pages,
        },
        {
            "type": 2,
            "style": 1,
            "label": "Refresh",
            "custom_id": f"dash:refresh:{active['worker_id'][:60]}:{cur_page}",
        },
    ]
    if dashboard_url and str(dashboard_url).startswith(("https://", "http://")):
        pg_buttons.append(
            {
                "type": 2,
                "style": 5,
                "label": "Open Dashboard",
                "url": str(dashboard_url),
            }
        )

    children.extend(
        [
            {
                "type": 10,
                "content": (
                    f"## Live Worker Dashboard · `{worker_id}`\n"
                    f"**Status:** `{state_lbl}` · **Provider:** `{provider}` · **Host:** `{host}` · **Updated:** <t:{ts}:R>"
                ),
            },
            {"type": 14, "divider": True, "spacing": 1},
            {
                "type": 10,
                "content": (
                    f"**RAM:** `{ram_bar}` `{mem_used / 1024:.1f}/{mem_total / 1024:.1f} GB` ({mem_pct:.0f}%) · **CPU:** `{cpu_pct}%`\n"
                    f"**Flutter SDK:** `{flutter_txt}` · **Android Emulator:** {emu_txt}\n"
                    f"**AVDs:** {avd_txt}\n"
                    f"**Allowed Repos:** {repos}"
                ),
            },
            {"type": 14, "divider": True, "spacing": 1},
            {
                "type": 10,
                "content": f"**Tasks · Page {cur_page}/{total_pages} (Total {total_tasks})**\n{tasks_body}",
            },
            {
                "type": 1,
                "components": pg_buttons,
            },
            {"type": 14, "divider": True, "spacing": 1},
            {
                "type": 10,
                "content": f"-# {len(wlist)} worker(s) · Auto-updates in place via REST · Pinned dashboard",
            },
        ]
    )

    return {
        "flags": IS_COMPONENTS_V2,
        "components": [{"type": 17, "accent_color": accent, "components": children}],
    }
