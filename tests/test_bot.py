import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


class VipBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bot.DATABASE_URL = None
        bot.DATABASE_PATH = Path(self.tmp.name) / "payments.sqlite3"
        bot.init_db()
        bot.VIP_PRICE_STARS = 50
        bot.INVOICE_PAYLOAD = "ai_uzbekistan_vip_v1"

    def tearDown(self):
        self.tmp.cleanup()

    def test_payment_is_saved_and_counted(self):
        bot.save_payment("charge-1", 123, 50, "XTR", "delivered", "https://t.me/+one")
        record = bot.payment_record("charge-1")
        total, recent = bot.payment_stats()
        self.assertEqual(record["status"], "delivered")
        self.assertEqual(total["orders"], 1)
        self.assertEqual(total["stars"], 50)
        self.assertEqual(recent["orders"], 1)

    def test_ai_quota_persists_and_resets_each_hour(self):
        with patch.object(bot, "AI_USAGE_LIMIT", 2):
            self.assertEqual(bot.reserve_ai_request(123, now=3601), 1)
            self.assertEqual(bot.reserve_ai_request(123, now=3599 + 2), 0)
            self.assertIsNone(bot.reserve_ai_request(123, now=7199))
            self.assertEqual(bot.reserve_ai_request(123, now=7200), 1)
            self.assertEqual(bot.reserve_ai_request(456, now=7200), 1)

    def test_ai_quota_concurrent_reservations(self):
        from concurrent.futures import ThreadPoolExecutor
        with patch.object(bot, "AI_USAGE_LIMIT", 3), ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: bot.reserve_ai_request(123, now=3601), range(12)))
        self.assertEqual(sum(result is not None for result in results), 3)

    def test_conversation_keeps_recent_messages(self):
        history = [{"role": "user", "content": str(i)} for i in range(8)]
        self.assertEqual(len(bot.conversation_messages(history)), 6)
        self.assertEqual(bot.conversation_messages(history)[0]["content"], "2")
        self.assertEqual(bot.conversation_messages(None), [])

    def test_funnel_counts_unique_users_and_paid_starts(self):
        bot.record_funnel_event(123, "start", "community")
        bot.record_funnel_event(123, "start")
        bot.record_funnel_event(456, "start")
        bot.record_funnel_event(123, "invoice")
        bot.save_payment("funnel-charge", 123, 50, "XTR", "delivered")
        self.assertEqual(bot.funnel_stats(), (2, 1, 1))
        self.assertIn({"source": "community", "starts": 1, "buyers": 1}, bot.funnel_sources())
        bot.save_payment("funnel-charge", 123, 50, "XTR", "refunded")
        self.assertEqual(bot.funnel_stats(), (2, 1, 1))

    def test_successful_payment_delivers_once(self):
        message = {"chat": {"id": 123}, "from": {"id": 123}}
        payment = {
            "invoice_payload": bot.INVOICE_PAYLOAD,
            "currency": "XTR",
            "total_amount": 50,
            "telegram_payment_charge_id": "charge-2",
        }
        with patch.object(bot, "create_invite_link", return_value="https://t.me/+unique") as invite, \
             patch.object(bot, "send_message", return_value={"ok": True}) as send, \
             patch.object(bot, "notify_admin"):
            bot.handle_successful_payment(message, payment)
            bot.handle_successful_payment(message, payment)
        self.assertEqual(invite.call_count, 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(bot.payment_record("charge-2")["status"], "delivered")

    def test_invalid_precheckout_is_rejected(self):
        query = {
            "id": "pre-1",
            "invoice_payload": bot.INVOICE_PAYLOAD,
            "currency": "XTR",
            "total_amount": 999,
        }
        with patch.object(bot, "tg", return_value={"ok": True}) as telegram:
            bot.handle_update({"pre_checkout_query": query})
        self.assertFalse(telegram.call_args.kwargs["ok"])

    def test_postgres_adapter_translates_placeholders(self):
        class FakeConnection:
            def __init__(self):
                self.query = None
            def execute(self, query, params):
                self.query = query
                return "ok"
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass
        raw = FakeConnection()
        adapter = bot.PostgresAdapter(raw)
        self.assertEqual(adapter.execute("SELECT * FROM t WHERE id = ?", (7,)), "ok")
        self.assertEqual(raw.query, "SELECT * FROM t WHERE id = %s")


    def test_admin_refund_revokes_invite_and_bans_member(self):
        bot.save_payment("charge-refund", 123, 50, "XTR", "delivered", "https://t.me/+unique")
        update = {"message": {"chat": {"id": 999, "type": "private"}, "text": "/refund charge-refund"}}
        with patch.object(bot, "ADMIN_CHAT_ID", "999"), \
             patch.object(bot, "VIP_CHANNEL_ID", "-100123"), \
             patch.object(bot, "tg", return_value={"ok": True}) as telegram, \
             patch.object(bot, "send_message", return_value={"ok": True}):
            bot.handle_update(update)
        self.assertEqual(bot.payment_record("charge-refund")["status"], "refunded")
        methods = [call.args[0] for call in telegram.call_args_list]
        self.assertEqual(methods, ["refundStarPayment", "revokeChatInviteLink", "banChatMember"])


if __name__ == "__main__":
    unittest.main()
