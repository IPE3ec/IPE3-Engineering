import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


LOGGER = logging.getLogger("alma.whatsapp")
MAX_BODY_BYTES = 1_000_000
MAX_MESSAGE_LENGTH = 1200
MAX_REPLY_LENGTH = 4096
UPSTREAM_TIMEOUT_SECONDS = 60


class ConfigurationError(RuntimeError):
    pass


class WebhookPayloadError(ValueError):
    pass


class UpstreamError(RuntimeError):
    pass


@dataclass(frozen=True)
class Configuration:
    verify_token: str
    app_secret: str
    access_token: str
    phone_number_id: str
    graph_api_version: str
    alma_api_url: str
    bridge_secret: str

    @classmethod
    def from_env(cls) -> "Configuration":
        values = {
            "verify_token": _required_env("WHATSAPP_VERIFY_TOKEN"),
            "app_secret": _required_env("WHATSAPP_APP_SECRET"),
            "access_token": _required_env("WHATSAPP_ACCESS_TOKEN"),
            "phone_number_id": _required_env("WHATSAPP_PHONE_NUMBER_ID"),
            "graph_api_version": _required_env("WHATSAPP_GRAPH_API_VERSION"),
            "alma_api_url": _required_env("ALMA_API_URL"),
            "bridge_secret": _required_env("ALMA_WHATSAPP_BRIDGE_SECRET"),
        }
        if not re.fullmatch(r"\d{1,32}", values["phone_number_id"]):
            raise ConfigurationError("WHATSAPP_PHONE_NUMBER_ID must be a numeric Meta ID.")
        if not re.fullmatch(r"v\d+\.\d+", values["graph_api_version"]):
            raise ConfigurationError("WHATSAPP_GRAPH_API_VERSION must look like vNN.N.")
        if not values["alma_api_url"].startswith("https://"):
            raise ConfigurationError("ALMA_API_URL must use HTTPS.")
        if len(values["bridge_secret"]) < 32:
            raise ConfigurationError("ALMA_WHATSAPP_BRIDGE_SECRET must be at least 32 characters.")
        return cls(**values)


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"Missing required setting: {name}")
    return value


def verify_meta_signature(raw_body: bytes, signature: str | None, app_secret: str) -> bool:
    if not signature or not re.fullmatch(r"sha256=[0-9a-fA-F]{64}", signature):
        return False
    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_challenge(query: dict[str, list[str]], expected_token: str) -> str | None:
    mode = query.get("hub.mode", [""])[0]
    token = query.get("hub.verify_token", [""])[0]
    challenge = query.get("hub.challenge", [""])[0]
    if mode != "subscribe" or not hmac.compare_digest(token, expected_token) or not challenge:
        return None
    return challenge


def extract_text_messages(payload: Any, phone_number_id: str) -> list[dict[str, str]]:
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        raise WebhookPayloadError("Unexpected WhatsApp webhook object.")
    entries = payload.get("entry", [])
    if not isinstance(entries, list):
        raise WebhookPayloadError("WhatsApp webhook entries must be a list.")

    messages: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise WebhookPayloadError("Invalid WhatsApp webhook entry.")
        changes = entry.get("changes", [])
        if not isinstance(changes, list):
            raise WebhookPayloadError("WhatsApp webhook changes must be a list.")
        for change in changes:
            if not isinstance(change, dict):
                raise WebhookPayloadError("Invalid WhatsApp webhook change.")
            if change.get("field") != "messages":
                continue
            value = change.get("value", {})
            if not isinstance(value, dict):
                raise WebhookPayloadError("Invalid WhatsApp webhook value.")
            inbound = value.get("messages", [])
            if not inbound:
                continue
            metadata = value.get("metadata", {})
            if not isinstance(metadata, dict):
                raise WebhookPayloadError("Invalid WhatsApp metadata.")
            if metadata.get("phone_number_id") != phone_number_id:
                raise WebhookPayloadError("Webhook phone number ID does not match configuration.")
            if not isinstance(inbound, list):
                raise WebhookPayloadError("WhatsApp messages must be a list.")

            for message in inbound:
                if not isinstance(message, dict):
                    raise WebhookPayloadError("Invalid WhatsApp message.")
                if message.get("type") != "text":
                    continue
                text = message.get("text", {})
                if not isinstance(text, dict):
                    raise WebhookPayloadError("Invalid WhatsApp text message.")
                sender_id = message.get("from_user_id") or message.get("from")
                message_id = message.get("id")
                body = text.get("body")
                if not isinstance(sender_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", sender_id):
                    raise WebhookPayloadError("Invalid WhatsApp sender ID.")
                if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9._=:-]{1,256}", message_id):
                    raise WebhookPayloadError("Invalid WhatsApp message ID.")
                if not isinstance(body, str) or not body.strip():
                    continue
                messages.append({
                    "sender_id": sender_id,
                    "message_id": message_id,
                    "text": body.strip(),
                })
    return messages


def call_alma_agent(config: Configuration, action: str, message: dict[str, str] | None = None) -> dict[str, Any]:
    request_data: dict[str, Any] = {
        "type": "whatsapp",
        "action": action,
        "bridgeSecret": config.bridge_secret,
        "messageId": message["message_id"] if message else "",
    }
    if message:
        if "sender_id" in message:
            request_data["senderId"] = message["sender_id"]
        if "text" in message:
            request_data["message"] = message["text"]
    request = Request(
        config.alma_api_url,
        data=json.dumps(request_data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise UpstreamError("ALMA Apps Script request failed.") from error
    if not isinstance(result, dict) or result.get("success") is not True:
        raise UpstreamError("ALMA did not accept the WhatsApp request.")
    return result


def send_whatsapp_text(config: Configuration, recipient: str, message: str) -> None:
    url = f"https://graph.facebook.com/{config.graph_api_version}/{config.phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "text",
        "text": {"preview_url": False, "body": message},
    }
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {config.access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise UpstreamError("Meta Graph API message delivery failed.") from error
    if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
        raise UpstreamError("Meta Graph API did not confirm message delivery.")


def process_incoming_message(config: Configuration, message: dict[str, str]) -> None:
    if len(message["text"]) > MAX_MESSAGE_LENGTH:
        result = call_alma_agent(
            config,
            "fallback",
            {"message_id": message["message_id"]},
        )
    else:
        result = call_alma_agent(config, "reply", message)
    if result.get("duplicate") is True:
        return
    claim = call_alma_agent(config, "claim", message)
    if claim.get("duplicate") is True:
        return
    reply = claim.get("reply")
    if not isinstance(reply, str) or not reply.strip() or len(reply) > MAX_REPLY_LENGTH:
        call_alma_agent(config, "release", message)
        raise UpstreamError("ALMA returned an invalid WhatsApp reply.")
    try:
        send_whatsapp_text(config, message["sender_id"], reply)
    except UpstreamError:
        try:
            call_alma_agent(config, "release", message)
        except UpstreamError:
            LOGGER.warning("Failed to release a WhatsApp reply after delivery failed.")
        raise
    try:
        call_alma_agent(config, "ack", message)
    except UpstreamError:
        LOGGER.warning("Reply delivered, but the Apps Script acknowledgement failed.")


class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlsplit(self.path)
        if path.path == "/healthz":
            self._send_text(200, "ok")
            return
        if path.path != "/webhook":
            self._send_json(404, {"success": False})
            return
        try:
            config = Configuration.from_env()
        except ConfigurationError:
            self._send_json(503, {"success": False})
            return
        challenge = verify_webhook_challenge(parse_qs(path.query), config.verify_token)
        if challenge is None:
            self._send_json(403, {"success": False})
            return
        self._send_text(200, challenge)

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/webhook":
            self._send_json(404, {"success": False})
            return
        try:
            config = Configuration.from_env()
        except ConfigurationError:
            self._send_json(503, {"success": False})
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"success": False})
            return
        if content_length <= 0 or content_length > MAX_BODY_BYTES:
            self._send_json(413 if content_length > MAX_BODY_BYTES else 400, {"success": False})
            return
        raw_body = self.rfile.read(content_length)
        if not verify_meta_signature(raw_body, self.headers.get("X-Hub-Signature-256"), config.app_secret):
            self._send_json(401, {"success": False})
            return
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            messages = extract_text_messages(payload, config.phone_number_id)
        except (UnicodeDecodeError, json.JSONDecodeError, WebhookPayloadError):
            self._send_json(400, {"success": False})
            return
        try:
            for message in messages:
                process_incoming_message(config, message)
        except UpstreamError:
            LOGGER.warning("WhatsApp message processing failed; asking Meta to retry.")
            self._send_json(503, {"success": False})
            return
        self._send_json(200, {"success": True})

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    server.daemon_threads = True
    LOGGER.info("WhatsApp webhook service listening on port %d.", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
