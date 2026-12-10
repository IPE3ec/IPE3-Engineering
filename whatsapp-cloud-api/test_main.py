import hashlib
import hmac
import unittest
from unittest.mock import patch

from main import (
    Configuration,
    UpstreamError,
    WebhookPayloadError,
    extract_text_messages,
    process_incoming_message,
    verify_meta_signature,
    verify_webhook_challenge,
)


TEST_CONFIG = Configuration(
    verify_token="verify-token",
    app_secret="app-secret",
    access_token="access-token",
    phone_number_id="12345",
    graph_api_version="v99.0",
    alma_api_url="https://script.google.com/macros/s/test/exec",
    bridge_secret="a" * 32,
)
TEST_MESSAGE = {
    "sender_id": "1234567890",
    "message_id": "wamid.test123",
    "text": "Hola",
}


class MetaSignatureTests(unittest.TestCase):
    def test_accepts_valid_signature(self):
        body = b'{"object":"whatsapp_business_account"}'
        secret = "test-app-secret"
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

        self.assertTrue(verify_meta_signature(body, "sha256=" + digest, secret))

    def test_rejects_missing_malformed_and_wrong_signatures(self):
        body = b'{"object":"whatsapp_business_account"}'

        self.assertFalse(verify_meta_signature(body, None, "test-app-secret"))
        self.assertFalse(verify_meta_signature(body, "sha256=invalid", "test-app-secret"))
        self.assertFalse(verify_meta_signature(body, "sha256=" + ("0" * 64), "test-app-secret"))


class WebhookChallengeTests(unittest.TestCase):
    def test_returns_challenge_only_for_matching_subscription_token(self):
        query = {
            "hub.mode": ["subscribe"],
            "hub.verify_token": ["secret-token"],
            "hub.challenge": ["challenge-value"],
        }

        self.assertEqual(verify_webhook_challenge(query, "secret-token"), "challenge-value")
        self.assertIsNone(verify_webhook_challenge(query, "different-token"))


class IncomingMessageTests(unittest.TestCase):
    def test_extracts_text_message_and_ignores_delivery_status(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "12345"},
                            "messages": [{
                                "from": "1234567890",
                                "id": "wamid.HBg123==",
                                "type": "text",
                                "text": {"body": "Hola"},
                            }],
                        },
                    },
                    {"field": "messages", "value": {"statuses": [{"status": "delivered"}]}},
                ],
            }],
        }

        self.assertEqual(
            extract_text_messages(payload, "12345"),
            [{
                "sender_id": "1234567890",
                "message_id": "wamid.HBg123==",
                "text": "Hola",
            }],
        )

    def test_rejects_a_message_for_a_different_phone_number_id(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "other-id"},
                        "messages": [{
                            "from": "1234567890",
                            "id": "wamid.123",
                            "type": "text",
                            "text": {"body": "Hola"},
                        }],
                    },
                }],
            }],
        }

        with self.assertRaises(WebhookPayloadError):
            extract_text_messages(payload, "12345")

    def test_rejects_malformed_metadata_without_raising_attribute_error(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "metadata": None,
                        "messages": [{"type": "text"}],
                    },
                }],
            }],
        }

        with self.assertRaises(WebhookPayloadError):
            extract_text_messages(payload, "12345")

    def test_ignores_non_text_messages(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "12345"},
                        "messages": [{
                            "from": "1234567890",
                            "id": "wamid.123",
                            "type": "image",
                        }],
                    },
                }],
            }],
        }

        self.assertEqual(extract_text_messages(payload, "12345"), [])


class MessageProcessingTests(unittest.TestCase):
    @patch("main.send_whatsapp_text")
    @patch("main.call_alma_agent")
    def test_claims_before_sending_and_acknowledges_delivery(self, call_alma, send_text):
        call_alma.side_effect = [
            {"success": True, "reply": "Hola"},
            {"success": True, "claimed": True, "reply": "Hola"},
            {"success": True},
        ]

        process_incoming_message(TEST_CONFIG, TEST_MESSAGE)

        self.assertEqual(
            [entry.args[1] for entry in call_alma.call_args_list],
            ["reply", "claim", "ack"],
        )
        send_text.assert_called_once_with(TEST_CONFIG, TEST_MESSAGE["sender_id"], "Hola")

    @patch("main.send_whatsapp_text")
    @patch("main.call_alma_agent")
    def test_does_not_send_a_reply_when_another_webhook_claimed_it(self, call_alma, send_text):
        call_alma.side_effect = [
            {"success": True, "reply": "Hola"},
            {"success": True, "duplicate": True},
        ]

        process_incoming_message(TEST_CONFIG, TEST_MESSAGE)

        send_text.assert_not_called()
        self.assertEqual([entry.args[1] for entry in call_alma.call_args_list], ["reply", "claim"])

    @patch("main.send_whatsapp_text", side_effect=UpstreamError("delivery failed"))
    @patch("main.call_alma_agent")
    def test_releases_a_claim_when_meta_delivery_fails(self, call_alma, send_text):
        call_alma.side_effect = [
            {"success": True, "reply": "Hola"},
            {"success": True, "claimed": True, "reply": "Hola"},
            {"success": True},
        ]

        with self.assertRaises(UpstreamError):
            process_incoming_message(TEST_CONFIG, TEST_MESSAGE)

        self.assertEqual(
            [entry.args[1] for entry in call_alma.call_args_list],
            ["reply", "claim", "release"],
        )

    @patch("main.send_whatsapp_text")
    @patch("main.call_alma_agent")
    def test_replies_with_a_summary_request_for_oversized_messages(self, call_alma, send_text):
        message = {**TEST_MESSAGE, "text": "x" * 1201}
        call_alma.side_effect = [
            {"success": True, "reply": "Por favor, resume tu mensaje."},
            {"success": True, "claimed": True, "reply": "Por favor, resume tu mensaje."},
            {"success": True},
        ]

        process_incoming_message(TEST_CONFIG, message)

        send_text.assert_called_once()
        self.assertIn("resume", send_text.call_args.args[2])
        self.assertEqual(
            [entry.args[1] for entry in call_alma.call_args_list],
            ["fallback", "claim", "ack"],
        )


if __name__ == "__main__":
    unittest.main()
