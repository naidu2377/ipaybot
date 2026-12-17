import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import uuid

import pymupdf
from PIL import Image
from telegram import Bot as TelegramBot
from telegram import Chat, Document, Message, MessageEntity, PhotoSize, Update, User
from telegram.constants import MessageEntityType
from telegram.error import BadRequest, Conflict
from telegram.ext import CommandHandler, MessageHandler

import bot
from guide import Guide
from run_bot_watch import watched_files


class BotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".bot-test-{uuid.uuid4().hex}"
        self.root.mkdir()
        self.supabase_url_patch = patch.object(bot, "SUPABASE_URL", "")
        self.supabase_key_patch = patch.object(bot, "SUPABASE_SECRET_KEY", "")
        self.supabase_url_patch.start()
        self.supabase_key_patch.start()
        bot.PHOTO_FILE_IDS.clear()
        self.knowledge_path = self.root / "knowledge_base.md"
        self.knowledge_path.write_text(
            "# Wallets\nPhonePe and Paytm are supported wallets.\n\n"
            "# Payments\nCheck the recipient, exact amount, and expiry before paying.\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.supabase_url_patch.stop()
        self.supabase_key_patch.stop()
        shutil.rmtree(self.root)

    def test_http_request_logs_do_not_emit_tokens_at_info_level(self):
        self.assertGreaterEqual(
            bot.logging.getLogger("httpx").getEffectiveLevel(),
            bot.logging.WARNING,
        )

    def test_locked_screenshot_classifier_uses_heading_and_locking_context(self):
        # Visible text from the supplied Order reference screenshot.
        self.assertEqual(
            bot._classify_locked_screenshot(
                "Order INR USDT 09/11/2026 - 15/11/2026 Locking Locking "
                "22:58:41 Income Activity Quota Balance Feedback received, "
                "waiting for processing Proceed"
            ),
            "order",
        )
        # Visible text from the supplied Withdrawal reference screenshot.
        self.assertEqual(
            bot._classify_locked_screenshot(
                "Withdrawal 08/11/2026 - 14/11/2026 Locking Locking "
                "09:05:04 14/11/2026 Quota Balance"
            ),
            "withdrawal",
        )
        self.assertIsNone(
            bot._classify_locked_screenshot("Withdrawal 100.00 Locking")
        )
        self.assertIsNone(bot._classify_locked_screenshot("Order Locking 100.00"))
        self.assertEqual(
            bot._classify_locked_screenshot(
                "INR USDT 09/11/2026 - 15/11/2026 Locking Locking "
                "22:58:41 Income Activity Quota Balance Feedback received, "
                "waiting for processing Proceed"
            ),
            "order",
        )
        self.assertIsNone(
            bot._classify_locked_screenshot(
                "INR USDT 09/11/2026 - 15/11/2026 Income Activity Quota "
                "Balance Feedback received, waiting for processing Proceed"
            )
        )
        self.assertEqual(
            bot._classify_locked_screenshot("Withdrawal Locking Locking Locking"),
            None,
        )
        self.assertIsNone(bot._classify_locked_screenshot("Order Locking"))
        self.assertIsNone(bot._classify_locked_screenshot("Locking 100 Quota 100"))
        self.assertIsNone(bot._classify_locked_screenshot("Order completed 100"))

    def test_screenshot_classifier_ignores_regular_ipay_dashboard_screens(self):
        dashboard_cases = (
            "iPAY Home Account Balance Deposit Withdraw Wallet Transaction History",
            "Account balance 1500 Deposit Withdraw Wallet Menu Transaction history",
            "Withdraw option Wallet Balance 200.00 Pending deposit transaction",
            "Order menu Withdraw Deposit Balance Account History",
            "iPAY dashboard Withdrawal menu Boost Sell payment transfer amount "
            "1500.00 balance 2000 profile account UPI bank locking notification",
            "Please sell /boost withdrawal ni ho rha",
        )
        for screenshot_text in dashboard_cases:
            with self.subTest(screenshot_text=screenshot_text):
                self.assertIsNone(bot._classify_screenshot(screenshot_text))
                self.assertIsNone(bot._classify_locked_screenshot(screenshot_text))

    def test_withdrawal_lock_requires_nearby_transaction_status_evidence(self):
        genuine_withdrawal = (
            "Withdrawal 08/11/2026 - 14/11/2026 Locking Locking "
            "09:05:04 14/11/2026 Quota Balance"
        )
        self.assertEqual(
            bot._classify_screenshot(genuine_withdrawal), "withdrawal"
        )
        self.assertEqual(
            bot._classify_screenshot(
                "08/11/2026 - 14/11/2026 Locking Withdrawal Locking "
                "09:05:04 Quota Balance"
            ),
            "withdrawal",
        )

        dashboard_with_unrelated_locking = (
            "iPAY Dashboard Withdrawal menu Boost Sell Payment Transfer "
            "Amount 1500.00 Balance 2000 Profile Account UPI Bank "
            "Locking notification"
        )
        self.assertIsNone(
            bot._classify_screenshot(dashboard_with_unrelated_locking)
        )
        self.assertIsNone(
            bot._classify_screenshot("Please sell /boost withdrawal ni ho rha")
        )

    def test_task_payment_layout_excludes_withdrawal_and_requires_order_lock_status(self):
        screenshot_ocr = (
            "Task ID po_4491681794076475052955485 Order ID 749DFDC051 "
            "UTR Expire Time 00:14:35 08/11/2026 Pay via bank name mobikwik "
            "Payer VPA 9852069804@mbkns Payer Card ID 449168_1791565314704 "
            "Payee Account ****0783 Payee Name KULDEEP KANTILAL SUTHAR "
            "Payee IFSC ****RAXX Amount 1500.00 "
            "Go to transfer (09:02) Paid"
        )
        self.assertIsNone(bot._classify_screenshot(screenshot_ocr))
        self.assertIsNone(bot._classify_locked_screenshot(screenshot_ocr))

        # UTR may be empty, IDs/amount/bank may vary, and masked values are valid.
        changed_values = screenshot_ocr.replace(
            "po_4491681794076475052955485", "po_123456789"
        ).replace("749DFDC051", "9988ABCD").replace(
            "mobikwik", "another bank"
        ).replace("1500.00", "25.50").replace(
            "00:14:35 08/11/2026", "99:59:59 09/12/2028"
        )
        self.assertIsNone(bot._classify_screenshot(changed_values))
        without_utr = screenshot_ocr.replace("UTR ", "")
        self.assertIsNone(bot._classify_screenshot(without_utr))

        # Only an explicit order-lock status raises this layout to ORDER_LOCKED.
        confirmed_order_lock = screenshot_ocr + " Order Locked"
        self.assertEqual(bot._classify_screenshot(confirmed_order_lock), "order")
        self.assertEqual(
            bot._classify_screenshot(changed_values + " Order Locked"), "order"
        )
        self.assertEqual(
            bot._classify_locked_screenshot(confirmed_order_lock), "order"
        )
        self.assertIsNone(
            bot._classify_screenshot(screenshot_ocr + " Withdrawal Locking")
        )
        self.assertIsNone(
            bot._classify_screenshot(screenshot_ocr + " Withdrawal Pending")
        )

        # One or two isolated indicators must not classify as a locked order.
        for partial in (
            "Task ID 123 Order ID 456 Go to transfer Paid",
            "Task ID 123 Order ID 456 Payer VPA Payer Card ID",
            "Go to transfer Paid Amount 1500.00",
        ):
            with self.subTest(partial=partial):
                self.assertIsNone(bot._classify_screenshot(partial))

        bot_data = {}
        with patch.object(
            bot.random,
            "choice",
            side_effect=lambda choices: choices[0],
        ) as choose:
            selected = bot._select_category_reply(
                bot.ORDER_IMAGE_REPLIES,
                bot_data,
                "screenshot_reply_choice:-100:7:order",
            )
        self.assertIn(selected, bot.ORDER_IMAGE_REPLIES)
        self.assertNotIn(selected, bot.WITHDRAWAL_IMAGE_REPLIES)
        self.assertEqual(list(choose.call_args.args[0]), list(bot.ORDER_IMAGE_REPLIES))

    def test_transition_information_lock_layouts_separate_order_and_withdrawal(self):
        order_transition = (
            "Transition Information Task ID po_942159179 Order ID 6AF9EB19000F "
            "UTR 631922777297 Expire Time 23:08:41 Pay via bank name mobikwik "
            "Payer VPA 9508737769@mbkns Payer Card ID 942159_1794763668251 "
            "Payee Account ****2697 Payee Name nithin Payee IFSC ****0151 "
            "Amount 330.00 Locking OK Paid"
        )
        withdrawal_transition = (
            "Transition Information Task ID pi_722316179 Order ID 6AFAEE210002 "
            "UTR Expire Time 17:35:57 Bank Name mobikwik "
            "Payee VPA 9680337179@mbk Payee Card ID 722316_1791104329116 "
            "Payer Name RobertChaturvedi Payer Account Order Amt 5000.00 "
            "Actual Amt 4999.99 Received -5000.00 INR Locking OK"
        )
        self.assertEqual(bot._classify_screenshot(order_transition), "order")
        self.assertEqual(
            bot._classify_locked_screenshot(order_transition), "order"
        )
        # A forwarded/compressed screenshot can lose its page heading. The
        # distinctive order field set must still win if OCR also invents an
        # unrelated "Withdrawal" token.
        order_transition_ocr = (
            order_transition.replace("Transition Information ", "")
            + " Withdrawal"
        )
        self.assertEqual(bot._classify_screenshot(order_transition_ocr), "order")
        self.assertEqual(
            bot._classify_locked_screenshot(order_transition_ocr), "order"
        )
        self.assertEqual(
            bot._classify_screenshot(withdrawal_transition), "withdrawal"
        )
        # The Render photo OCR can omit several field labels after Telegram
        # compression. UTR remains decisive when a category-specific field
        # and the visible Transition Information locking status survive OCR.
        sparse_order_transition = (
            "Transition Information Task ID po_942159179 Order ID 6AF9EB19000F "
            "UTR 631922777297 Payer VPA wallet@upi Locking"
        )
        sparse_withdrawal_transition = (
            "Transition Information Task ID pi_722316179 Order ID 6AFAEE210002 "
            "UTR Bank Name paytm Received -5000 INR Locking"
        )
        self.assertEqual(bot._classify_screenshot(sparse_order_transition), "order")
        self.assertEqual(
            bot._classify_screenshot(sparse_withdrawal_transition), "withdrawal"
        )
        self.assertIsNone(
            bot._classify_screenshot(
                order_transition.replace("UTR 631922777297", "UTR")
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                withdrawal_transition + " UTR 631922777297"
            )
        )
        self.assertEqual(
            bot._classify_locked_screenshot(withdrawal_transition), "withdrawal"
        )
        withdrawal_transition_ocr = withdrawal_transition.replace(
            "Transition Information ", ""
        )
        self.assertEqual(
            bot._classify_screenshot(withdrawal_transition_ocr), "withdrawal"
        )

        # The low-resolution withdrawal layout has recurring OCR confusions:
        # 1D/ID, Gok Nome/Bank Name, Onder Arr/Order Amt, and Recetved/Received.
        withdrawal_transition_ocr = (
            "Transition Information Task 1D pi_722316179 Order ID 6AFAEE210002 "
            "Gok Nome Peyee VPA 9680337179@mbk Payee Card ID 722316_1791104329116 "
            "Payer Accourt Onder Arr 5000.00 Acmel Ari 4999.99 Recetved "
            "-5000.00 INR Locking"
        )
        self.assertEqual(
            bot._classify_screenshot(withdrawal_transition_ocr), "withdrawal"
        )

        # Complete field layouts still require a visible locking status.
        self.assertIsNone(
            bot._classify_screenshot(order_transition.replace(" Locking", ""))
        )
        self.assertIsNone(
            bot._classify_screenshot(
                withdrawal_transition.replace(" Locking", "")
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Transition Information Task ID 1 Order ID 2 UTR "
                "Amount 330.00 Locking"
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Transition Information Task ID 1 Order ID 2 UTR Locking"
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Transition Information Task ID 1 Order ID 2 UTR "
                "220732002331 Locking"
            )
        )

        self.assertEqual(len(bot.ORDER_IMAGE_REPLIES), 10)
        self.assertEqual(len(bot.WITHDRAWAL_IMAGE_REPLIES), 10)
        self.assertEqual(len(bot.WITHDRAWAL_PENDING_IMAGE_REPLIES), 10)
        for category, templates, ocr in (
            ("order", bot.ORDER_IMAGE_REPLIES, order_transition),
            ("withdrawal", bot.WITHDRAWAL_IMAGE_REPLIES, withdrawal_transition),
        ):
            selected = bot._select_category_reply(templates, {}, f"transition:{category}")
            self.assertIn(selected, templates)
            self.assertEqual(bot._classify_screenshot(ocr), category)

    def test_visual_lock_stamp_recovers_structured_withdrawal_transition(self):
        from PIL import ImageDraw

        withdrawal_ocr = (
            "Transition Information Task ID pi_123456789 Order ID 6AAA00000001 "
            "UTR ia Expire Time 17:35:57 16/11/2026 "
            "Bank Name Payee VPA samplebank demo@upi "
            "Payee Card ID Payer Name 123456 Demo User "
            "Payer Account Order Amt 5000.00 Actual Amt Received "
            "4999.99 -5000.00 INR"
        )
        self.assertIsNone(bot._classify_screenshot(withdrawal_ocr))

        image = Image.new("RGB", (578, 1280), "white")
        draw = ImageDraw.Draw(image)
        draw.ellipse(
            (387, 742, 523, 859),
            outline=(238, 110, 115),
            width=18,
        )
        encoded = BytesIO()
        image.save(encoded, format="PNG")
        image_bytes = encoded.getvalue()
        self.assertTrue(bot._has_transition_locking_stamp(image_bytes))

        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
            ),
        )
        message = SimpleNamespace(
            message_id=990,
            photo=[SimpleNamespace(file_id="visual-lock-stamp")],
            document=None,
            caption="iPAY, can you check this screenshot?",
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=990, type="private"),
            effective_user=SimpleNamespace(id=991),
        )

        async def scenario():
            with (
                patch.object(
                    bot,
                    "_download_screenshot_bytes",
                    new=AsyncMock(return_value=image_bytes),
                ),
                patch.object(
                    bot,
                    "_read_screenshot_text",
                    new=AsyncMock(return_value=withdrawal_ocr),
                ),
                patch.object(bot, "_track_issue_spike", new=AsyncMock()),
            ):
                await bot.group_screenshot_handler(update, context)

        with patch.object(bot, "DB_PATH", self.root / "visual-lock-stamp.sqlite3"):
            asyncio.run(scenario())

        context.bot.send_message.assert_awaited_once()
        self.assertIn(
            context.bot.send_message.await_args.kwargs["text"],
            bot.WITHDRAWAL_IMAGE_REPLIES,
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Transition Information Task ID 1 Order ID 2 Bank Name "
                "Payee VPA",
                visual_locking_stamp=True,
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "iPAY Dashboard account balance 5000 Withdrawal menu",
                visual_locking_stamp=True,
            )
        )

    def test_gemini_vision_must_agree_with_validated_ocr_candidate(self):
        image_buffer = BytesIO()
        Image.new("RGB", (32, 32), "white").save(image_buffer, format="PNG")
        image_bytes = image_buffer.getvalue()
        result = {
            "category": "WITHDRAWAL_LOCKING",
            "is_ipay_screen": True,
            "transaction_type": "withdrawal",
            "visible_status": "Withdrawal Locking",
            "evidence": ["Withdrawal heading", "Locking status"],
            "negative_evidence": [],
            "confidence": 0.96,
            "reason": "The transaction page visibly shows a locked withdrawal.",
        }
        generate_content = AsyncMock(
            return_value=SimpleNamespace(text=json.dumps(result))
        )
        client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content)
            )
        )

        with patch.object(
            bot.asyncio,
            "wait_for",
            wraps=asyncio.wait_for,
        ) as wait_for:
            confirmed = asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        self.assertEqual(
            wait_for.call_args.kwargs["timeout"],
            bot.SCREENSHOT_VISION_TIMEOUT_SECONDS,
        )
        self.assertTrue(confirmed)
        call = generate_content.await_args
        self.assertEqual(call.kwargs["model"], bot.GEMINI_MODEL)
        self.assertEqual(call.kwargs["config"].response_mime_type, "application/json")
        self.assertEqual(call.kwargs["contents"][0].inline_data.mime_type, "image/jpeg")

        result["category"] = "OTHER_IPAY_SCREEN"
        generate_content.return_value = SimpleNamespace(text=json.dumps(result))
        self.assertFalse(
            asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        )

        generate_content.return_value = SimpleNamespace(text='{"category":')
        self.assertFalse(
            asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        )

        result.update(
            category="WITHDRAWAL_LOCKING",
            confidence=0.5,
        )
        generate_content.return_value = SimpleNamespace(text=json.dumps(result))
        self.assertFalse(
            asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        )

        generate_content.side_effect = TimeoutError("simulated timeout")
        self.assertIsNone(
            asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        )

        generate_content.side_effect = bot.genai_errors.ServerError(
            503,
            {"error": {"code": 503, "status": "UNAVAILABLE"}},
        )
        self.assertIsNone(
            asyncio.run(
                bot._gemini_confirms_screenshot_category(
                    client,
                    image_bytes,
                    "Withdrawal Locking 100 Quota -100 Balance 27",
                    "withdrawal",
                )
            )
        )

    def test_screenshot_classifier_detects_only_clear_withdrawal_pending_status(self):
        reference_ocr = (
            "Withdrawal 07/11/2026 13/11/2026 Pending "
            "MobiKwik 200.00 Pending Quota Rs 200.00 Balance Rs 36.22"
        )
        self.assertEqual(
            bot._classify_screenshot(reference_ocr),
            "withdrawal_pending",
        )
        multi_row_pending_ocr = (
            "Withdrawal 01/01/2026 - 02/01/2026 Pending "
            "50.00 Quota -50.00 Balance 20.00 "
            "25.00 Pending Quota -25.00 Balance 45.00"
        )
        self.assertEqual(
            bot._classify_screenshot(multi_row_pending_ocr),
            "withdrawal_pending",
        )
        self.assertIsNone(bot._classify_screenshot("Withdrawal Pending"))
        self.assertIsNone(
            bot._classify_screenshot(
                "Withdrawal Pending Successful Quota 200 Balance 36"
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Withdrawal Failed Pending Quota 200 Balance 36"
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Withdrawal Rejected Pending Quota 200 Balance 36"
            )
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Order Pending Quota 200 Balance 36"
            )
        )
        self.assertEqual(
            bot._classify_screenshot(
                "Withdrawal 08/11/2026 - 14/11/2026 Locking Locking Pending "
                "09:05:04 Quota Balance"
            ),
            "withdrawal",
        )
        self.assertIsNone(
            bot._classify_screenshot(
                "Order Locking Pending 100.00 Quota 104.00 Balance 5.00"
            )
        )
        self.assertIsNone(bot._classify_screenshot("Unrelated Pending photo"))
        self.assertIsNone(
            bot._classify_screenshot("Withdraw menu Pending Balance Rs 200")
        )
        self.assertIsNone(
            bot._classify_screenshot("Withdrawal page Pending notice only")
        )
        self.assertIsNone(bot._classify_screenshot(""))

    def test_locked_screenshot_templates_keep_category_specific_timing(self):
        expected_order_replies = (
            "◆ iPAY – ORDER LOCKED UPDATE\n\n"
            "⚠️ Possible causes:\n"
            "▪️ Wallet logout during transactions.\n"
            "▪️ Connection interruptions.\n"
            "▪️ Bank daily limit reached.\n\n"
            "🔄 Relink your wallet and verify your UPI and bank account.\n"
            "▪️ Check your bank transaction limits.\n\n"
            "⏳ Allow up to 24 hours for processing.\n"
            "📞 Still locked? Contact Support with Order ID and UID.\n\n"
            "◆ STAY UPDATED!",
            "◆ iPAY – LOCKED ORDER GUIDANCE\n\n"
            "⚠️ Your order may be affected by:\n"
            "▪️ Unstable wallet connection.\n"
            "▪️ Wallet logout during processing.\n"
            "▪️ Bank receiving limit reached.\n\n"
            "🔄 SOLUTIONS:\n"
            "▪️ Check your bank limits.\n"
            "▪️ Ensure UPI and bank account are active.\n"
            "▪️ Relink your wallet.\n\n"
            "⏳ Allow 24 hours for verification.\n"
            "📞 Contact Support with Order ID and UID if unresolved.",
            "◆ iPAY – ORDER STATUS NOTICE\n\n"
            "🔒 Order locking may occur due to wallet disconnection, logout during transactions, or bank limits.\n\n"
            "🔄 Please relink your wallet and ensure your UPI ID and bank account are active.\n\n"
            "▪️ Verify your daily bank transaction limits.\n\n"
            "⏳ Allow up to 24 hours for processing.\n"
            "📞 If unresolved, share your Order ID and UID with Support.\n\n"
            "◆ CHECK • RELINK • VERIFY!",
            "◆ iPAY – ORDER LOCK SUPPORT\n\n"
            "⚠️ CHECK THESE:\n"
            "▪️ Wallet connection stability.\n"
            "▪️ Active UPI and bank account.\n"
            "▪️ Daily bank transaction limits.\n"
            "▪️ Wallet logout during an active transaction.\n\n"
            "🔄 Relink your wallet to refresh the connection.\n\n"
            "⏳ Allow up to 24 hours for system processing.\n"
            "📞 Contact Support with Order ID and UID if still locked.",
            "◆ iPAY – IMPORTANT ORDER GUIDANCE\n\n"
            "🔒 Orders may lock due to interrupted connections, wallet logout, or exceeded bank limits.\n\n"
            "🔄 ACTION REQUIRED:\n"
            "▪️ Relink your wallet.\n"
            "▪️ Verify your UPI and bank account.\n"
            "▪️ Check daily receiving limits.\n\n"
            "⏳ Wait up to 24 hours for verification and processing.\n\n"
            "📞 Contact Customer Support with your Order ID and UID if the issue continues.",
            "◆ iPAY – LOCKED ORDER UPDATE\n\n"
            "⚠️ Possible reasons:\n"
            "▪️ Bank transaction limit reached.\n"
            "▪️ Wallet disconnected during processing.\n"
            "▪️ Wallet logout during an active transaction.\n\n"
            "🔄 Restore your wallet connection and verify your linked UPI and bank account.\n\n"
            "▪️ Check your bank limits.\n\n"
            "⏳ Allow 24 hours for processing.\n"
            "📞 Still locked? Contact Support with Order ID and UID.",
            "◆ iPAY – ORDER VERIFICATION\n\n"
            "🔄 Please complete these checks:\n"
            "▪️ Relink your wallet.\n"
            "▪️ Confirm your UPI and bank account are active.\n"
            "▪️ Check your bank's daily limits.\n\n"
            "⚠️ Wallet logout or an unstable connection during transactions may cause locking.\n\n"
            "⏳ Allow up to 24 hours for processing.\n"
            "📞 Contact Support with Order ID and UID if unresolved.",
            "◆ iPAY – ORDER LOCK NOTICE\n\n"
            "⚠️ Check whether:\n"
            "▪️ Your wallet was logged out during a transaction.\n"
            "▪️ Your wallet connection was interrupted.\n"
            "▪️ Your bank limit was reached.\n\n"
            "🔄 Relink your wallet and verify your bank and UPI details.\n\n"
            "⏳ Allow up to 24 hours for system verification.\n"
            "📞 If still locked, contact Support with Order ID and UID.",
            "◆ iPAY – ORDER PROCESSING GUIDE\n\n"
            "🔒 A locked order may involve wallet disconnection, transaction-time logout, or bank limit issues.\n\n"
            "▪️ Ensure your bank account and UPI are active.\n"
            "▪️ Check your daily transaction limits.\n"
            "▪️ Relink your wallet to refresh the connection.\n\n"
            "⏳ Allow up to 24 hours for processing.\n\n"
            "📞 For further help, share your Order ID and UID with Support.",
            "◆ iPAY – ORDER LOCKED ASSISTANCE\n\n"
            "⚠️ IMPORTANT CHECKS:\n"
            "▪️ Active wallet connection.\n"
            "▪️ No logout during transactions.\n"
            "▪️ Bank daily transaction and receiving limits.\n\n"
            "🔄 Relink your wallet and verify your UPI and bank account.\n\n"
            "⏳ Allow up to 24 hours for verification and processing.\n"
            "📞 If the order remains locked, contact Support with Order ID and UID.\n\n"
            "◆ CHECK • RELINK • STAY UPDATED!",
        )
        self.assertEqual(bot.ORDER_IMAGE_REPLIES, expected_order_replies)
        self.assertEqual(len(bot.ORDER_IMAGE_REPLIES), 10)
        self.assertEqual(len(bot.WITHDRAWAL_IMAGE_REPLIES), 10)
        self.assertEqual(len(set(bot.ORDER_IMAGE_REPLIES)), 10)
        self.assertEqual(len(set(bot.WITHDRAWAL_IMAGE_REPLIES)), 10)
        self.assertTrue(
            set(bot.ORDER_IMAGE_REPLIES).isdisjoint(bot.WITHDRAWAL_IMAGE_REPLIES)
        )
        self.assertTrue(
            set(bot.ORDER_IMAGE_REPLIES).isdisjoint(
                bot.WITHDRAWAL_PENDING_IMAGE_REPLIES
            )
        )
        self.assertIn(
            bot._resolution_for_issue("locked")["resolution"],
            bot.ORDER_IMAGE_REPLIES,
        )
        self.assertTrue(all("24 hours" in text for text in bot.ORDER_IMAGE_REPLIES))
        self.assertTrue(all("24 hours" in text for text in bot.WITHDRAWAL_IMAGE_REPLIES))
        self.assertTrue(all("limit" not in text.casefold() for text in bot.WITHDRAWAL_IMAGE_REPLIES))
        self.assertTrue(all(
            "relink your wallet" in text.casefold()
            or "restore your wallet connection" in text.casefold()
            for text in bot.WITHDRAWAL_IMAGE_REPLIES
        ))

    def test_withdrawal_pending_templates_meet_all_response_requirements(self):
        templates = bot.WITHDRAWAL_PENDING_IMAGE_REPLIES
        self.assertEqual(len(templates), 10)
        self.assertEqual(len(set(templates)), 10)
        numbering_emojis = tuple(
            f"{number}\ufe0f\u20e3" for number in range(1, 10)
        ) + ("🔟",)
        for template in templates:
            normalized = template.casefold()
            self.assertFalse(template.startswith(numbering_emojis))
            self.assertIn("pending", normalized)
            self.assertIn("5–10 minutes", template)
            self.assertIn("withdrawal history", normalized)
            self.assertIn("customer support", normalized)
            self.assertIn("10 minutes", normalized)
            self.assertIn("updated screenshot", normalized)
        self.assertFalse(any("successful" in text.casefold() for text in templates))

    def test_duplicate_warning_templates_are_randomized_and_unnumbered(self):
        templates = bot.DUPLICATE_IMAGE_WARNING_TEMPLATES
        self.assertEqual(len(templates), 5)
        self.assertEqual(len(set(templates)), 5)
        numbering_emojis = tuple(
            f"{number}\ufe0f\u20e3" for number in range(1, 10)
        ) + ("🔟",)
        self.assertTrue(all(not text.startswith(numbering_emojis) for text in templates))

        for template in templates:
            with self.subTest(template=template), patch.object(
                bot.random,
                "choice",
                return_value=template,
            ) as choose:
                bot_data = {}
                self.assertEqual(
                    bot._select_duplicate_image_warning(bot_data),
                    template,
                )
                self.assertEqual(bot_data["last_duplicate_image_warning"], template)
                choose.assert_called_once()

        bot_data = {"last_duplicate_image_warning": templates[0]}
        with patch.object(
            bot.random,
            "choice",
            side_effect=lambda choices: choices[0],
        ) as choose:
            selected = bot._select_duplicate_image_warning(bot_data)
        self.assertNotEqual(selected, templates[0])
        self.assertNotIn(templates[0], choose.call_args.args[0])

    def test_tesseract_ocr_honors_configured_executable(self):
        fake_pytesseract = SimpleNamespace(
            pytesseract=SimpleNamespace(tesseract_cmd=""),
            image_to_string=Mock(return_value="Order Locking 100 Quota 104"),
            Output=MagicMock(),
        )
        fake_image = MagicMock(width=1000, height=1000)
        fake_image.__enter__.return_value = fake_image
        fake_image.__exit__.return_value = False
        with patch.dict("sys.modules", {
            "PIL": SimpleNamespace(Image=SimpleNamespace(open=Mock(return_value=fake_image)), ImageOps=MagicMock()),
            "pytesseract": fake_pytesseract,
        }), patch.dict("os.environ", {"TESSERACT_CMD": "/usr/bin/tesseract"}), patch.object(
            bot, "_resolve_tesseract_command", return_value="/usr/bin/tesseract"
        ), patch.object(bot, "_preprocess_screenshot_for_ocr", return_value=fake_image):
            self.assertEqual(bot._tesseract_ocr_bytes(b"image"), "Order Locking 100 Quota 104")
        self.assertEqual(fake_pytesseract.pytesseract.tesseract_cmd, "/usr/bin/tesseract")
        fake_pytesseract.image_to_string.assert_called_once_with(
            fake_image,
            lang="eng",
            config="--psm 6",
            timeout=bot.SCREENSHOT_OCR_TIMEOUT_SECONDS,
        )

    def test_tesseract_processes_are_serialized(self):
        state_lock = threading.Lock()
        first_started = threading.Event()
        release_first = threading.Event()
        active_calls = 0
        max_active_calls = 0

        def fake_process(call_id):
            nonlocal active_calls, max_active_calls
            with state_lock:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
                if call_id == 1:
                    first_started.set()
            if call_id == 1:
                release_first.wait(timeout=2)
            with state_lock:
                active_calls -= 1
            return call_id

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(bot._run_tesseract_process, fake_process, 1)
            self.assertTrue(first_started.wait(timeout=1))
            second = executor.submit(bot._run_tesseract_process, fake_process, 2)
            time.sleep(0.05)
            with state_lock:
                self.assertEqual(active_calls, 1)
            release_first.set()
            self.assertEqual(first.result(timeout=1), 1)
            self.assertEqual(second.result(timeout=1), 2)

        self.assertEqual(max_active_calls, 1)

    def test_tesseract_auto_detection_finds_install_under_program_files(self):
        install_root = self.root / "Programs"
        executable = install_root / "Tesseract-OCR" / "tesseract.exe"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"test executable placeholder")
        with patch.dict("os.environ", {
            "TESSERACT_CMD": "",
            "ProgramFiles": str(install_root),
            "ProgramFiles(x86)": "",
            "LOCALAPPDATA": "",
        }, clear=False), patch.object(bot.shutil, "which", return_value=None):
            resolved = bot._resolve_tesseract_command()
        self.assertEqual(resolved, str(executable.resolve()))

    def test_tesseract_auto_detection_finds_documents_install(self):
        documents = self.root / "Documents"
        documents.mkdir()
        executable = documents / "tesseract.exe"
        executable.write_bytes(b"test executable placeholder")
        with patch.object(bot.Path, "home", return_value=self.root), patch.dict(
            "os.environ",
            {"TESSERACT_CMD": "", "ProgramFiles": "", "ProgramFiles(x86)": "", "LOCALAPPDATA": ""},
            clear=False,
        ), patch.object(bot.shutil, "which", return_value=None):
            resolved = bot._resolve_tesseract_command()
        self.assertEqual(resolved, str(executable.resolve()))

    def test_invalid_configured_tesseract_path_does_not_fall_back_to_path(self):
        configured = str(self.root / "missing-tesseract.exe")
        with patch.dict("os.environ", {"TESSERACT_CMD": configured}), patch.object(
            bot.shutil, "which", return_value=None
        ) as which:
            self.assertIsNone(bot._resolve_tesseract_command())
        which.assert_called_once_with(configured)

    def test_tesseract_ocr_reports_clear_error_when_not_installed(self):
        with patch.object(bot, "_resolve_tesseract_command", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Install Tesseract"):
                bot._tesseract_ocr_bytes(b"image")

    def test_tesseract_diagnostic_reports_version_languages_and_readiness(self):
        fake_pytesseract = SimpleNamespace(
            pytesseract=SimpleNamespace(tesseract_cmd=""),
            get_tesseract_version=Mock(return_value="5.4.1\n"),
            get_languages=Mock(return_value=["osd", "eng"]),
        )
        with patch.object(bot, "_resolve_tesseract_command", return_value="fake-tesseract"), \
                patch.object(bot.os.path, "isfile", return_value=True), \
                patch.object(bot.os, "access", return_value=True), \
                patch.dict("sys.modules", {"pytesseract": fake_pytesseract}):
            status = bot.diagnose_tesseract()
        self.assertEqual(status["version"], "5.4.1")
        self.assertEqual(status["languages"], ["eng", "osd"])
        self.assertTrue(status["available"])
        self.assertTrue(status["ready"])
        self.assertEqual(fake_pytesseract.pytesseract.tesseract_cmd, "fake-tesseract")

    def test_issue_spike_alert_sends_only_aggregate_details_once(self):
        user = SimpleNamespace(id=801, username="private-user", first_name="Private")
        message = SimpleNamespace(
            message_id=902,
            date=datetime.now(timezone.utc),
            from_user=user,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
            effective_user=user,
        )
        telegram_bot = SimpleNamespace(send_message=AsyncMock())

        with (
            patch.object(bot, "DB_PATH", self.root / "issue-spikes.sqlite3"),
            patch.object(bot, "ISSUE_SPIKE_CHAT_ID", "-100900"),
            patch.object(bot, "ISSUE_SPIKE_THRESHOLD", 1),
        ):
            asyncio.run(bot._track_issue_spike(update, "ORDER_LOCKED", telegram_bot))
            asyncio.run(bot._track_issue_spike(update, "ORDER_LOCKED", telegram_bot))

        telegram_bot.send_message.assert_awaited_once()
        sent_text = telegram_bot.send_message.await_args.kwargs["text"]
        self.assertIn("ORDER_LOCKED", sent_text)
        self.assertIn("Reports: 1", sent_text)
        self.assertNotIn("801", sent_text)
        self.assertNotIn("private-user", sent_text)

    def test_ocr_preprocessing_upscales_small_dark_screenshots_without_cropping(self):
        from PIL import Image

        source = Image.new("RGB", (600, 300), (10, 10, 10))
        processed = bot._preprocess_screenshot_for_ocr(source)
        self.assertEqual(processed.mode, "L")
        self.assertEqual(processed.size, (1200, 600))
        self.assertGreater(processed.getpixel((0, 0)), 240)

    def test_ocr_preprocessing_caps_large_screenshots_and_preserves_aspect(self):
        from PIL import Image

        source = Image.new("RGB", (5000, 2500), "white")
        processed = bot._preprocess_screenshot_for_ocr(source)
        self.assertEqual(processed.size, (3600, 1800))

    def test_locked_screenshot_classifier_accepts_layout_variations(self):
        order_variations = (
            "Order INR USDT 09/11/2026 - 15/11/2026 Locking Locking "
            "22:58:41 Income Activity Quota Balance Feedback received "
            "waiting for processing Proceed",
            "INR USDT 09/11/2026 - 15/11/2026 Locking income activity "
            "quota balance feedback received waiting for processing proceed "
            "22:58:41",
            "Order USDT INR 09/11/2026 - 15/11/2026 locking "
            "22:58:41 Income Activity Quota Balance feedback received "
            "waiting for processing Proceed",
        )
        withdrawal_variations = (
            "Locking Withdrawal 08/11/2026 - 14/11/2026 Locking "
            "09:05:04 quota balance",
            "Withdrawal 08/11/2026 - 14/11/2026 Locking "
            "Quota Balance 09:05:04",
            "Withdrawal Locking 08/11/2026 - 14/11/2026 "
            "09:05:04 Locking available balance quota",
        )
        for text in order_variations:
            self.assertEqual(bot._classify_locked_screenshot(text), "order")
        for text in withdrawal_variations:
            self.assertEqual(bot._classify_locked_screenshot(text), "withdrawal")

    def test_every_screenshot_template_is_a_possible_random_choice(self):
        for templates in (
            bot.ORDER_IMAGE_REPLIES,
            bot.WITHDRAWAL_IMAGE_REPLIES,
            bot.WITHDRAWAL_PENDING_IMAGE_REPLIES,
        ):
            for template in templates:
                with patch.object(bot.random, "choice", return_value=template) as choose:
                    self.assertEqual(bot.random.choice(list(templates)), template)
                    choose.assert_called_once()

    def test_group_screenshot_handler_replies_once_and_varies_for_same_user(self):
        async def scenario():
            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={}),
                bot=SimpleNamespace(
                    send_message=AsyncMock(),
                    delete_message=AsyncMock(),
                    username="ipaybot",
                ),
            )
            message = SimpleNamespace(
                message_id=11,
                photo=[SimpleNamespace(file_id="photo")],
                document=None,
            )
            update = SimpleNamespace(
                effective_message=message,
                effective_chat=SimpleNamespace(id=-100, type="supergroup"),
                effective_user=SimpleNamespace(id=5),
            )
            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(side_effect=[b"image-a", b"image-b"]),
            ), patch.object(
                bot,
                "_read_screenshot_text",
                new=AsyncMock(
                    return_value=(
                        "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                        "Locking 22:58:41 Income Activity Quota Balance "
                        "Feedback received waiting for processing Proceed"
                    )
                ),
            ), patch.object(
                bot.random,
                "choice",
                side_effect=lambda options: options[0],
            ):
                await bot.group_screenshot_handler(update, context)
                first = context.bot.send_message.await_args.kwargs["text"]
                self.assertEqual(
                    context.bot.send_message.await_args.kwargs["reply_to_message_id"],
                    message.message_id,
                )
                await bot.group_screenshot_handler(update, context)
                self.assertEqual(context.bot.send_message.await_count, 1)

                message.message_id = 12
                await bot.group_screenshot_handler(update, context)
                second = context.bot.send_message.await_args.kwargs["text"]
                self.assertNotEqual(first, second)

        with patch.object(bot, "DB_PATH", self.root / "screenshot-replies.sqlite3"):
            asyncio.run(scenario())
        self.assertGreaterEqual(
            bot.logging.getLogger("httpcore").getEffectiveLevel(),
            bot.logging.WARNING,
        )

    def test_screenshot_without_explicit_ipay_question_is_not_replied_to(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(send_message=AsyncMock(), username="ipaybot"),
        )
        message = SimpleNamespace(
            message_id=15,
            photo=[SimpleNamespace(file_id="photo")],
            document=None,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-100, type="supergroup"),
            effective_user=SimpleNamespace(id=5),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "no-screenshot-reply.sqlite3"),
            patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(return_value=b"payment-image"),
            ),
            patch.object(
                bot,
                "_read_screenshot_text",
                new=AsyncMock(return_value="Paytm Success Transaction complete"),
            ) as read_text,
        ):
            asyncio.run(bot.group_screenshot_handler(update, context))

        read_text.assert_awaited_once()
        context.bot.send_message.assert_not_awaited()

    def test_bot_authored_screenshot_is_not_claimed_deleted_or_replied_to(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
                username="ipaybot",
            ),
        )
        message = SimpleNamespace(
            message_id=17,
            photo=[SimpleNamespace(file_id="rose-welcome-photo")],
            document=None,
            from_user=SimpleNamespace(id=7777, username="MissRose_bot", is_bot=True),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=message.from_user,
            effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        )
        with (
            patch.object(bot, "_claim_screenshot_reply") as claim,
            patch.object(bot, "_download_screenshot_bytes", new=AsyncMock()) as download,
        ):
            asyncio.run(
                bot.group_screenshot_handler(
                    update,
                    context,
                )
            )

        claim.assert_not_called()
        download.assert_not_awaited()
        context.bot.delete_message.assert_not_awaited()
        context.bot.send_message.assert_not_awaited()

    def test_screenshot_replies_parse_html_formatting(self):
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(bot._reply_to_screenshot(context, -100, 16, "<b>Payment</b>"))
        context.bot.send_message.assert_awaited_once_with(
            chat_id=-100,
            text="<b>Payment</b>",
            parse_mode="HTML",
            reply_to_message_id=16,
        )

    def test_concurrent_pending_uploads_are_replied_once_and_anchored_correctly(self):
        async def scenario():
            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={}),
                bot=SimpleNamespace(send_message=AsyncMock(), username="ipaybot"),
            )

            def make_update(message_id, file_id, media_type):
                message = SimpleNamespace(
                    message_id=message_id,
                    photo=(
                        [SimpleNamespace(file_id=file_id)]
                        if media_type == "photo"
                        else []
                    ),
                    document=(
                        SimpleNamespace(file_id=file_id, mime_type="image/png")
                        if media_type == "document"
                        else None
                    ),
                    caption="@ipaybot iPAY, can you check this screenshot?",
                )
                return SimpleNamespace(
                    effective_message=message,
                    effective_chat=SimpleNamespace(id=-100, type="supergroup"),
                    effective_user=SimpleNamespace(id=12),
                )

            updates = [
                make_update(71, "pending-photo-a", "photo"),
                make_update(72, "pending-document-b", "document"),
                make_update(73, "order-photo", "photo"),
                make_update(71, "pending-photo-a", "photo"),
            ]
            transcripts = {
                "pending-photo-a": (
                    "Withdrawal 07/11/2026 Pending MobiKwik 200.00 "
                    "Quota Rs 200.00 Balance Rs 36.22"
                ),
                "pending-document-b": (
                    "Withdrawal Pending transaction 100.00 "
                    "Quota Rs 100.00 Balance Rs 236.00"
                ),
                "order-photo": (
                    "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                    "Locking 22:58:41 Income Activity Quota Balance "
                    "Feedback received waiting for processing Proceed"
                ),
            }
            delays = {
                "pending-photo-a": 0.02,
                "pending-document-b": 0.01,
                "order-photo": 0,
            }

            async def download_image(message, _context):
                file_id = (
                    message.photo[-1].file_id
                    if message.photo
                    else message.document.file_id
                )
                return file_id.encode("utf-8")

            async def read_ocr(message, _context, image_bytes=None):
                file_id = (
                    message.photo[-1].file_id
                    if message.photo
                    else message.document.file_id
                )
                await asyncio.sleep(delays[file_id])
                return transcripts[file_id]

            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=download_image,
            ), patch.object(
                bot,
                "_read_screenshot_text",
                new=read_ocr,
            ), patch.object(
                bot.random,
                "choice",
                side_effect=lambda choices: choices[0],
            ):
                await asyncio.gather(
                    *(
                        bot.group_screenshot_handler(update, context)
                        for update in updates
                    )
                )
                self.assertEqual(context.bot.send_message.await_count, 3)
                replies = {}
                for call in context.bot.send_message.await_args_list:
                    message_id = call.kwargs["reply_to_message_id"]
                    self.assertNotIn(message_id, replies)
                    replies[message_id] = call.kwargs["text"]

                self.assertEqual(set(replies), {71, 72, 73})
                self.assertIn(replies[71], bot.WITHDRAWAL_PENDING_IMAGE_REPLIES)
                self.assertIn(replies[72], bot.WITHDRAWAL_PENDING_IMAGE_REPLIES)
                self.assertIn(replies[73], bot.ORDER_IMAGE_REPLIES)
                self.assertNotEqual(replies[71], replies[72])

        with patch.object(
            bot,
            "DB_PATH",
            self.root / "concurrent-withdrawal-pending.sqlite3",
        ):
            asyncio.run(scenario())

    def test_screenshot_reply_claim_persists_across_restart(self):
        db_path = self.root / "screenshot-claims.sqlite3"
        schema_key = str(db_path.resolve())
        with patch.object(bot, "DB_PATH", db_path):
            self.assertTrue(bot._claim_screenshot_reply(-100, 31))
            bot._DB_INITIALIZED_PATHS.discard(schema_key)
            self.assertFalse(bot._claim_screenshot_reply(-100, 31))
            self.assertTrue(bot._claim_screenshot_reply(-100, 32))

    def test_screenshot_claim_uses_atomic_supabase_upsert(self):
        response = SimpleNamespace(data=[{"chat_id": -100, "message_id": 33}])
        table = MagicMock()
        table.upsert.return_value.execute.return_value = response
        client = MagicMock()
        client.table.return_value = table
        with patch.object(bot, "supabase_enabled", return_value=True), patch.object(
            bot, "supabase_client", return_value=client
        ):
            self.assertTrue(bot._claim_screenshot_reply(-100, 33))
            response.data = []
            self.assertFalse(bot._claim_screenshot_reply(-100, 33))
        table.upsert.assert_called_with(
            {"chat_id": -100, "message_id": 33},
            on_conflict="chat_id,message_id",
            ignore_duplicates=True,
        )

    def test_screenshot_claim_falls_back_to_sqlite_when_supabase_fails(self):
        db_path = self.root / "screenshot-claim-fallback.sqlite3"
        schema_key = str(db_path.resolve())
        with patch.object(bot, "DB_PATH", db_path), patch.object(
            bot, "supabase_enabled", return_value=True
        ), patch.object(
            bot, "supabase_client", side_effect=RuntimeError("storage unavailable")
        ), self.assertLogs("ipay-bot", level="WARNING") as logs:
            self.assertTrue(bot._claim_screenshot_reply(-100, 34))
            self.assertFalse(bot._claim_screenshot_reply(-100, 34))
        bot._DB_INITIALIZED_PATHS.discard(schema_key)
        self.assertTrue(any("SCREENSHOT CLAIM FALLBACK" in line for line in logs.output))

    def test_supabase_storage_checks_screenshot_cooldown_table(self):
        response = SimpleNamespace(data=[])
        client = MagicMock()
        client.table.return_value.select.return_value.limit.return_value.execute.return_value = (
            response
        )
        with patch.object(bot, "supabase_enabled", return_value=True), patch.object(
            bot, "supabase_client", return_value=client
        ):
            bot.initialize_supabase_storage()

        client.table.assert_any_call("screenshot_image_cooldowns")
        client.table.return_value.select.assert_any_call("user_id")

    def test_screenshot_image_cooldown_is_scoped_and_expires_after_five_minutes(self):
        image_hash = "a" * 64
        different_image_hash = "b" * 64
        db_path = self.root / "screenshot-image-cooldowns.sqlite3"
        schema_key = str(db_path.resolve())
        with patch.object(bot, "DB_PATH", db_path):
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1000)
            )
            self.assertFalse(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1299.9)
            )
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(
                    100, different_image_hash, now=1001
                )
            )
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(200, image_hash, now=1001)
            )
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1300)
            )
            bot._DB_INITIALIZED_PATHS.discard(schema_key)
            self.assertFalse(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1301)
            )

    def test_screenshot_image_cooldown_supports_configured_duration(self):
        image_hash = "f" * 64
        with (
            patch.object(bot, "DB_PATH", self.root / "configured-cooldown.sqlite3"),
            patch.object(bot, "SCREENSHOT_IMAGE_COOLDOWN_SECONDS", 60),
        ):
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1000)
            )
            self.assertFalse(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1059.9)
            )
            self.assertTrue(
                bot._claim_screenshot_image_cooldown(100, image_hash, now=1060)
            )

    def test_screenshot_image_cooldown_allows_recompressed_images(self):
        original = Image.new("RGB", (32, 32), "white")
        png_bytes = BytesIO()
        jpeg_bytes = BytesIO()
        original.save(png_bytes, format="PNG")
        original.save(jpeg_bytes, format="JPEG")
        png_hash = bot._screenshot_image_hash(png_bytes.getvalue())
        jpeg_hash = bot._screenshot_image_hash(jpeg_bytes.getvalue())
        self.assertNotEqual(png_hash, jpeg_hash)

        with patch.object(bot, "DB_PATH", self.root / "recompressed-images.sqlite3"):
            self.assertTrue(bot._claim_screenshot_image_cooldown(42, png_hash, now=10))
            self.assertTrue(bot._claim_screenshot_image_cooldown(42, jpeg_hash, now=11))

    def test_concurrent_screenshot_image_cooldown_reserves_only_once(self):
        db_path = self.root / "concurrent-image-cooldown.sqlite3"
        image_hash = "c" * 64

        async def scenario():
            return await asyncio.gather(
                *(
                    asyncio.to_thread(
                        bot._claim_screenshot_image_cooldown,
                        333,
                        image_hash,
                        2000,
                    )
                    for _ in range(8)
                )
            )

        with patch.object(bot, "DB_PATH", db_path):
            results = asyncio.run(scenario())
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_screenshot_image_cooldown_uses_supabase_rpc(self):
        response = SimpleNamespace(data=True)
        client = MagicMock()
        client.rpc.return_value.execute.return_value = response
        with patch.object(bot, "supabase_enabled", return_value=True), patch.object(
            bot, "supabase_client", return_value=client
        ):
            self.assertTrue(bot._claim_screenshot_image_cooldown(12, "d" * 64))
            response.data = False
            self.assertFalse(bot._claim_screenshot_image_cooldown(12, "d" * 64))
        client.rpc.assert_called_with(
            "reserve_screenshot_image_cooldown",
            {"p_user_id": 12, "p_image_hash": "d" * 64},
        )

    def test_configured_screenshot_cooldown_passes_seconds_to_supabase(self):
        response = SimpleNamespace(data=True)
        client = MagicMock()
        client.rpc.return_value.execute.return_value = response
        with (
            patch.object(bot, "supabase_enabled", return_value=True),
            patch.object(bot, "supabase_client", return_value=client),
            patch.object(bot, "SCREENSHOT_IMAGE_COOLDOWN_SECONDS", 90),
        ):
            self.assertTrue(bot._claim_screenshot_image_cooldown(12, "a" * 64))
        client.rpc.assert_called_with(
            "reserve_screenshot_image_cooldown",
            {
                "p_user_id": 12,
                "p_image_hash": "a" * 64,
                "p_cooldown_seconds": 90,
            },
        )

    def test_screenshot_image_cooldown_falls_back_to_sqlite_on_supabase_error(self):
        from postgrest.exceptions import APIError

        db_path = self.root / "supabase-cooldown-fallback.sqlite3"
        image_hash = "e" * 64
        api_error = APIError(
            {
                "message": "Could not find function public.reserve_screenshot_image_cooldown",
                "code": "PGRST202",
                "details": "Function missing from the schema cache",
                "hint": "Apply the screenshot cooldown migration",
            }
        )
        with (
            patch.object(bot, "DB_PATH", db_path),
            patch.object(bot, "SUPABASE_SECRET_KEY", "do-not-log-this-secret"),
            patch.object(bot, "supabase_enabled", return_value=True),
            patch.object(bot, "supabase_client", side_effect=api_error),
            self.assertLogs("ipay-bot", level="WARNING") as logs,
        ):
            self.assertTrue(bot._claim_screenshot_image_cooldown(89, image_hash))
            self.assertFalse(bot._claim_screenshot_image_cooldown(89, image_hash))
        log_text = "\n".join(logs.output)
        self.assertIn("using local SQLite", log_text)
        self.assertIn("PGRST202", log_text)
        self.assertIn("reserve_screenshot_image_cooldown", log_text)
        self.assertNotIn("do-not-log-this-secret", log_text)

    def test_screenshot_ocr_failure_is_logged_without_replying_or_logging_image_data(self):
        async def scenario():
            download = SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=b"private-image-data")
            )
            context = SimpleNamespace(
                bot=SimpleNamespace(
                    get_file=AsyncMock(return_value=download),
                )
            )
            message = SimpleNamespace(
                photo=[SimpleNamespace(file_id="photo")],
                document=None,
            )
            with patch.dict("sys.modules", {
                "PIL": SimpleNamespace(Image=object()),
                "pytesseract": SimpleNamespace(),
            }), patch.object(
                bot.asyncio,
                "to_thread",
                new=AsyncMock(side_effect=RuntimeError("private-image-data")),
            ), self.assertLogs("ipay-bot", level="WARNING") as logs:
                self.assertIsNone(
                    await bot._read_screenshot_text(
                        message,
                        context,
                        image_bytes=b"private-image-data",
                    )
                )
            self.assertTrue(any("RuntimeError" in line for line in logs.output))
            self.assertNotIn("private-image-data", "\n".join(logs.output))

        asyncio.run(scenario())

    def test_screenshot_download_rejects_oversized_images_before_download(self):
        message = SimpleNamespace(
            message_id=57,
            photo=[
                SimpleNamespace(
                    file_id="large-photo",
                    file_size=bot.MAX_SCREENSHOT_BYTES + 1,
                )
            ],
            document=None,
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(get_file=AsyncMock()),
        )
        with self.assertLogs("ipay-bot", level="WARNING"):
            result = asyncio.run(bot._download_screenshot_bytes(message, context))
        self.assertIsNone(result)
        context.bot.get_file.assert_not_awaited()

    def test_screenshot_download_rejects_invalid_image_content(self):
        telegram_file = SimpleNamespace(
            download_as_bytearray=AsyncMock(return_value=b"not-an-image")
        )
        message = SimpleNamespace(
            message_id=58,
            photo=[SimpleNamespace(file_id="bad-photo")],
            document=None,
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(get_file=AsyncMock(return_value=telegram_file)),
        )
        with self.assertLogs("ipay-bot", level="WARNING"):
            result = asyncio.run(bot._download_screenshot_bytes(message, context))
        self.assertIsNone(result)

    def test_screenshot_download_accepts_jpeg_png_and_webp(self):
        async def scenario():
            for image_format in ("JPEG", "PNG", "WEBP"):
                with self.subTest(image_format=image_format):
                    image = Image.new("RGB", (32, 24), "white")
                    encoded = BytesIO()
                    image.save(encoded, format=image_format)
                    image_bytes = encoded.getvalue()
                    telegram_file = SimpleNamespace(
                        download_as_bytearray=AsyncMock(return_value=image_bytes)
                    )
                    context = SimpleNamespace(
                        bot=SimpleNamespace(
                            get_file=AsyncMock(return_value=telegram_file)
                        )
                    )
                    message = SimpleNamespace(
                        message_id=59,
                        photo=[SimpleNamespace(file_id=f"{image_format}-id")],
                        document=None,
                    )

                    self.assertEqual(
                        await bot._download_screenshot_bytes(message, context),
                        image_bytes,
                    )
                    context.bot.get_file.assert_awaited_once_with(
                        f"{image_format}-id"
                    )

        asyncio.run(scenario())

    def test_screenshot_download_failure_is_logged_with_traceback(self):
        message = SimpleNamespace(
            message_id=60,
            photo=[SimpleNamespace(file_id="unavailable-file-id")],
            document=None,
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(
                get_file=AsyncMock(side_effect=RuntimeError("download unavailable"))
            )
        )
        with self.assertLogs("ipay-bot", level="WARNING") as logs:
            result = asyncio.run(bot._download_screenshot_bytes(message, context))
        self.assertIsNone(result)
        self.assertIn("IMAGE DOWNLOAD FAILED", "\n".join(logs.output))
        self.assertIn("_download_screenshot_bytes", "\n".join(logs.output))

    def test_screenshot_ocr_logs_stages_without_logging_image_or_ocr_content(self):
        async def scenario():
            download = SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=b"private-image-data")
            )
            context = SimpleNamespace(
                bot=SimpleNamespace(get_file=AsyncMock(return_value=download))
            )
            message = SimpleNamespace(
                message_id=42,
                photo=[SimpleNamespace(file_id="photo")],
                document=None,
            )
            image = MagicMock()
            image.width = 640
            image.height = 480
            image.__enter__.return_value = image
            image.__exit__.return_value = False
            image.verify = Mock()
            with patch.dict("sys.modules", {
                "PIL": SimpleNamespace(Image=SimpleNamespace(
                    open=Mock(return_value=image)
                )),
                "pytesseract": SimpleNamespace(),
            }), patch.object(
                bot.asyncio,
                "to_thread",
                new=AsyncMock(return_value="Withdrawal Locking private-ocr-text"),
            ), self.assertLogs("ipay-bot", level="INFO") as logs:
                text = await bot._read_screenshot_text(message, context)

            self.assertEqual(text, "Withdrawal Locking private-ocr-text")
            output = "\n".join(logs.output)
            self.assertIn("IMAGE DOWNLOADED", output)
            self.assertIn("OCR STARTED", output)
            self.assertIn("OCR COMPLETED", output)
            self.assertNotIn("private-image-data", output)
            self.assertNotIn("private-ocr-text", output)

        asyncio.run(scenario())

    def test_group_screenshot_handler_handles_unclear_unrelated_and_concurrent_uploads(self):
        async def scenario():
            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={}),
                bot=SimpleNamespace(send_message=AsyncMock(), username="ipaybot"),
            )

            def make_update(message_id, user_id, file_id):
                return SimpleNamespace(
                    effective_message=SimpleNamespace(
                        message_id=message_id,
                        photo=[SimpleNamespace(file_id=file_id)],
                        document=None,
                    ),
                    effective_chat=SimpleNamespace(id=-100, type="supergroup"),
                    effective_user=SimpleNamespace(id=user_id),
                )

            async def download_image(message, _context):
                file_id = message.photo[-1].file_id
                return None if file_id == "unavailable" else file_id.encode("utf-8")

            async def transcript(message, _context, image_bytes=None):
                values = {
                    "unclear": "",
                    "unavailable": "",
                    "ambiguous": "Locking 100 Quota 100",
                    "unrelated": "Holiday photo at the beach",
                    "dashboard": (
                        "Balance 2603.18 Total Earnings 1370.14 Total Withdrawal "
                        "233493 Pending Locking 0 Common Functions Bonus Deposit "
                        "Withdrawal Bill History Telegram Language Password"
                    ),
                    "profile": (
                        "Profile Account UID Balance 3500.00 Services Telegram "
                        "Language Password Secondary Password"
                    ),
                    "withdrawal-icon": (
                        "Home Balance 2603.18 Common Functions Deposit "
                        "Withdrawal Bill History Pending Locking"
                    ),
                    "blank-utr-incomplete": (
                        "Transition Information Task ID 1 Order ID 2 UTR Locking"
                    ),
                    "populated-utr-incomplete": (
                        "Transition Information Task ID 1 Order ID 2 "
                        "UTR 220732002331 Locking"
                    ),
                    "order-a": (
                        "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                        "Locking 22:58:41 Income Activity Quota Balance "
                        "Feedback received waiting for processing Proceed"
                    ),
                    "withdrawal-a": (
                        "Withdrawal 08/11/2026 - 14/11/2026 Locking "
                        "Locking 09:05:04 Quota Balance"
                    ),
                    "order-b": (
                        "INR USDT 09/11/2026 - 15/11/2026 Locking "
                        "22:58:41 Income Activity Quota Balance "
                        "Feedback received waiting for processing Proceed"
                    ),
                    "withdrawal-b": (
                        "Withdraw 08/11/2026 - 14/11/2026 Locking "
                        "09:05:04 Quota Balance"
                    ),
                }
                await asyncio.sleep(0)
                return values[message.photo[-1].file_id]

            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=download_image,
            ), patch.object(bot, "_read_screenshot_text", new=transcript):
                unclear = make_update(21, 1, "unclear")
                ambiguous = make_update(28, 1, "ambiguous")
                unrelated = make_update(22, 1, "unrelated")
                await bot.group_screenshot_handler(unclear, context)
                await bot.group_screenshot_handler(
                    make_update(29, 1, "unavailable"), context
                )
                await bot.group_screenshot_handler(ambiguous, context)
                await bot.group_screenshot_handler(unrelated, context)
                for file_id in (
                    "dashboard",
                    "profile",
                    "withdrawal-icon",
                    "blank-utr-incomplete",
                    "populated-utr-incomplete",
                ):
                    await bot.group_screenshot_handler(
                        make_update(30 + len(file_id), 1, file_id), context
                    )
                self.assertEqual(context.bot.send_message.await_count, 0)

                uploads = [
                    make_update(23, 2, "order-a"),
                    make_update(24, 3, "withdrawal-a"),
                    make_update(25, 4, "order-b"),
                    make_update(26, 5, "withdrawal-b"),
                ]
                await asyncio.gather(*[
                    bot.group_screenshot_handler(update, context) for update in uploads
                ])
                duplicate_uploads = [
                    make_update(27, 6, "order-a"),
                    make_update(27, 6, "order-a"),
                ]
                await asyncio.gather(*[
                    bot.group_screenshot_handler(update, context)
                    for update in duplicate_uploads
                ])
                self.assertEqual(context.bot.send_message.await_count, 5)
                reply_ids = {
                    call.kwargs["reply_to_message_id"]
                    for call in context.bot.send_message.await_args_list
                }
                self.assertEqual(reply_ids, {23, 24, 25, 26, 27})

        with patch.object(bot, "DB_PATH", self.root / "concurrent-screenshots.sqlite3"):
            asyncio.run(scenario())

    def test_group_screenshot_handler_deletes_duplicate_image_documents(self):
        async def scenario():
            context = SimpleNamespace(
                application=SimpleNamespace(bot_data={}),
                bot=SimpleNamespace(
                    send_message=AsyncMock(),
                    delete_message=AsyncMock(),
                    username="ipaybot",
                ),
            )
            message = SimpleNamespace(
                message_id=41,
                photo=[],
                document=SimpleNamespace(file_id="image-document", mime_type="image/png"),
                caption="@ipaybot iPAY, can you check this screenshot?",
            )
            update = SimpleNamespace(
                effective_message=message,
                effective_chat=SimpleNamespace(id=-100, type="group"),
                effective_user=SimpleNamespace(id=8, username="image_sender"),
            )
            duplicate = SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=42,
                    photo=[],
                    document=SimpleNamespace(
                        file_id="same-image-document", mime_type="image/jpeg"
                    ),
                    caption="@ipaybot iPAY, can you check this screenshot?",
                ),
                effective_chat=SimpleNamespace(id=-100, type="group"),
                effective_user=SimpleNamespace(id=8, username="image_sender"),
            )
            ocr = AsyncMock(
                return_value=(
                    "Withdrawal 08/11/2026 - 14/11/2026 Locking "
                    "Locking 09:05:04 Quota Balance"
                )
            )
            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(return_value=b"withdrawal-image"),
            ), patch.object(
                bot,
                "_read_screenshot_text",
                new=ocr,
            ), patch.object(bot.random, "choice", side_effect=lambda options: options[0]):
                await bot.group_screenshot_handler(update, context)
                await bot.group_screenshot_handler(duplicate, context)

            self.assertEqual(ocr.await_count, 1)
            sent_messages = context.bot.send_message.await_args_list
            self.assertEqual(len(sent_messages), 2)
            replies = [
                call for call in sent_messages
                if call.kwargs["text"] in bot.WITHDRAWAL_IMAGE_REPLIES
            ]
            warnings = [
                call for call in sent_messages
                if call.kwargs["text"].startswith("⚠️ Hi ")
            ]
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0].kwargs["reply_to_message_id"], 41)
            self.assertEqual(len(warnings), 1)
            self.assertIn(
                '<a href="tg://user?id=8">image_sender</a> (@image_sender)',
                warnings[0].kwargs["text"],
            )
            self.assertEqual(warnings[0].kwargs["parse_mode"], "HTML")
            context.bot.delete_message.assert_awaited_once_with(
                chat_id=-100,
                message_id=42,
            )

        with patch.object(bot, "DB_PATH", self.root / "image-documents.sqlite3"):
            asyncio.run(scenario())

    def test_screenshot_duplicate_protection_covers_all_categories_across_groups(self):
        categories = (
            (
                "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                "Locking 22:58:41 Income Activity Quota Balance "
                "Feedback received waiting for processing Proceed",
                bot.ORDER_IMAGE_REPLIES,
            ),
            (
                "Withdrawal 08/11/2026 - 14/11/2026 Locking "
                "Locking 09:05:04 Quota Balance",
                bot.WITHDRAWAL_IMAGE_REPLIES,
            ),
            (
                "Withdrawal Pending transaction 100.00 Quota 100.00 "
                "Balance 27.00",
                bot.WITHDRAWAL_PENDING_IMAGE_REPLIES,
            ),
        )

        for index, (ocr_text, category_templates) in enumerate(categories):
            with self.subTest(category=index):
                context = SimpleNamespace(
                    application=SimpleNamespace(bot_data={}),
                    bot=SimpleNamespace(
                        send_message=AsyncMock(),
                        delete_message=AsyncMock(),
                        username="ipaybot",
                    ),
                )

                def make_update(message_id, chat_id, as_document=False):
                    return SimpleNamespace(
                        effective_message=SimpleNamespace(
                            message_id=message_id,
                            photo=(
                                []
                                if as_document
                                else [SimpleNamespace(file_id=f"image-{index}")]
                            ),
                            document=(
                                SimpleNamespace(
                                    file_id=f"image-{index}",
                                    mime_type="image/png",
                                )
                                if as_document
                                else None
                            ),
                            caption="@ipaybot iPAY, can you check this screenshot?",
                        ),
                        effective_chat=SimpleNamespace(
                            id=chat_id,
                            type="supergroup",
                        ),
                        effective_user=SimpleNamespace(
                            id=501,
                            username="image_sender",
                        ),
                    )

                updates = [
                    make_update(800 + index * 2, -1000 - index),
                    make_update(801 + index * 2, -2000 - index, as_document=True),
                ]
                ocr = AsyncMock(return_value=ocr_text)

                async def scenario():
                    await asyncio.gather(
                        *(
                            bot.group_screenshot_handler(update, context)
                            for update in updates
                        )
                    )

                with patch.object(
                    bot,
                    "DB_PATH",
                    self.root / f"category-cooldown-{index}.sqlite3",
                ), patch.object(
                    bot,
                    "_download_screenshot_bytes",
                    new=AsyncMock(return_value=b"identical-image"),
                ), patch.object(
                    bot,
                    "_read_screenshot_text",
                    new=ocr,
                ), patch.object(
                    bot.random,
                    "choice",
                    side_effect=lambda choices: choices[0],
                ):
                    asyncio.run(scenario())

                self.assertEqual(ocr.await_count, 1)
                calls = context.bot.send_message.await_args_list
                self.assertEqual(len(calls), 2)
                texts = [call.kwargs["text"] for call in calls]
                warnings = [
                    text for text in texts
                    if text.startswith("⚠️ Hi ")
                ]
                self.assertEqual(len(warnings), 1)
                self.assertIn(
                    '<a href="tg://user?id=501">image_sender</a> (@image_sender)',
                    warnings[0],
                )
                self.assertEqual(
                    sum(text in category_templates for text in texts),
                    1,
                )
                context.bot.delete_message.assert_awaited_once()
                self.assertIn(
                    context.bot.delete_message.await_args.kwargs["message_id"],
                    {update.effective_message.message_id for update in updates},
                )

    def test_repeated_locked_images_only_reply_to_the_first_upload(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
                username="ipaybot",
            ),
        )
        updates = [
            SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=900 + index,
                    photo=[SimpleNamespace(file_id="same-image")],
                    document=None,
                    caption="@ipaybot iPAY, can you check this screenshot?",
                ),
                effective_chat=SimpleNamespace(id=-900, type="group"),
                effective_user=SimpleNamespace(id=901, username="image_sender"),
            )
            for index in range(5)
        ]
        ocr = AsyncMock(
            return_value=(
                "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                "Locking 22:58:41 Income Activity Quota Balance "
                "Feedback received waiting for processing Proceed"
            )
        )

        async def scenario():
            for update in updates:
                await bot.group_screenshot_handler(update, context)

        with patch.object(
            bot,
            "DB_PATH",
            self.root / "five-duplicate-uploads.sqlite3",
        ), patch.object(
            bot,
            "_download_screenshot_bytes",
            new=AsyncMock(return_value=b"same-image-bytes"),
        ), patch.object(
            bot,
            "_read_screenshot_text",
            new=ocr,
        ), patch.object(
            bot.random,
            "choice",
            side_effect=lambda choices: choices[0],
        ):
            asyncio.run(scenario())

        self.assertEqual(ocr.await_count, 1)
        calls = context.bot.send_message.await_args_list
        self.assertEqual(len(calls), 5)
        replies = [
            call for call in calls
            if call.kwargs["text"] in bot.ORDER_IMAGE_REPLIES
        ]
        warnings = [
            call for call in calls
            if call.kwargs["text"].startswith("⚠️ Hi ")
        ]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].kwargs["reply_to_message_id"], 900)
        self.assertEqual(len(warnings), 4)
        self.assertTrue(
            all(
                '<a href="tg://user?id=901">image_sender</a> (@image_sender)'
                in call.kwargs["text"]
                for call in warnings
            )
        )
        self.assertEqual(
            [call.kwargs["message_id"] for call in context.bot.delete_message.await_args_list],
            [901, 902, 903, 904],
        )

    def test_duplicate_warning_reports_failed_delete_without_false_claim(self):
        from telegram.error import Forbidden

        pending_ocr = (
            "Withdrawal Pending transaction 100.00 Quota 100.00 "
            "Balance 27.00"
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(side_effect=Forbidden("not enough rights")),
            ),
        )

        def make_update(message_id):
            return SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=message_id,
                    photo=[SimpleNamespace(file_id=f"image-{message_id}")],
                    document=None,
                ),
                effective_chat=SimpleNamespace(id=-901, type="supergroup"),
                effective_user=SimpleNamespace(id=902, first_name="Test User"),
            )

        async def scenario():
            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(return_value=b"same-duplicate-image"),
            ), patch.object(
                bot,
                "_read_screenshot_text",
                new=AsyncMock(return_value=pending_ocr),
            ):
                await bot.group_screenshot_handler(make_update(910), context)
                await bot.group_screenshot_handler(make_update(911), context)

        with patch.object(bot, "DB_PATH", self.root / "failed-delete.sqlite3"):
            asyncio.run(scenario())

        context.bot.delete_message.assert_awaited_once_with(
            chat_id=-901,
            message_id=911,
        )
        warning = context.bot.send_message.await_args.kwargs["text"]
        self.assertIn(
            '<a href="tg://user?id=902">Test User</a>',
            warning,
        )
        self.assertNotIn("User ID", warning)
        self.assertIn(
            "The bot could not delete the repeated image. Please remove it manually.",
            warning,
        )
        self.assertNotIn("Your repeated image has been deleted", warning)

    def test_duplicate_photo_is_deleted_in_private_chat(self):
        pending_ocr = (
            "Withdrawal Pending transaction 100.00 Quota 100.00 "
            "Balance 27.00"
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
                username="ipaybot",
            ),
        )

        def make_update(message_id):
            return SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=message_id,
                    photo=[SimpleNamespace(file_id=f"private-{message_id}")],
                    document=None,
                ),
                effective_chat=SimpleNamespace(id=903, type="private"),
                effective_user=SimpleNamespace(id=904, username="ipay_member"),
            )

        async def scenario():
            with patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(return_value=b"private-same-image"),
            ), patch.object(
                bot,
                "_read_screenshot_text",
                new=AsyncMock(return_value=pending_ocr),
            ):
                await bot.group_screenshot_handler(make_update(920), context)
                await bot.group_screenshot_handler(make_update(921), context)

        with patch.object(bot, "DB_PATH", self.root / "private-duplicate.sqlite3"):
            asyncio.run(scenario())

        context.bot.delete_message.assert_awaited_once_with(
            chat_id=903,
            message_id=921,
        )
        self.assertIn(
            '<a href="tg://user?id=904">ipay_member</a> (@ipay_member)',
            context.bot.send_message.await_args.kwargs["text"],
        )
        self.assertEqual(
            context.bot.send_message.await_args.kwargs["text"],
            "⚠️ Hi <a href=\"tg://user?id=904\">ipay_member</a> (@ipay_member), "
            "duplicate image detected!\n\n"
            "🗑️ Your repeated image has been deleted.\n\n"
            "⏳ Please wait 5 minutes before sending the same image again.\n\n"
            "◆ THANK YOU FOR YOUR COOPERATION!",
        )

    def test_duplicate_warning_greets_and_mentions_user_and_schedules_cleanup(self):
        created_tasks = []

        def create_task(coroutine, **kwargs):
            task = asyncio.create_task(coroutine, **kwargs)
            created_tasks.append(task)
            return task

        application = SimpleNamespace(
            bot_data={},
            create_task=Mock(side_effect=create_task),
        )
        context = SimpleNamespace(
            application=application,
            bot=SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=930)
                ),
                delete_message=AsyncMock(),
            ),
        )
        cleanup = AsyncMock()

        async def scenario():
            with patch.object(
                bot,
                "_delete_duplicate_warning_after_delay",
                new=cleanup,
            ):
                await bot._send_duplicate_screenshot_warning(
                    context,
                    chat_id=-905,
                    message_id=929,
                    username="test_member",
                    first_name="<Test & Member>",
                    user_id=905,
                )
                await asyncio.gather(*created_tasks)

        asyncio.run(scenario())

        sent = context.bot.send_message.await_args.kwargs
        self.assertIn(
            'Hi <a href="tg://user?id=905">&lt;Test &amp; Member&gt;</a> '
            '(@test_member)',
            sent["text"],
        )
        self.assertEqual(sent["parse_mode"], "HTML")
        application.create_task.assert_called_once()
        self.assertEqual(
            application.create_task.call_args.kwargs["name"],
            "delete-duplicate-warning--905-930",
        )
        cleanup.assert_awaited_once_with(context, -905, 930)

    def test_duplicate_warning_cleanup_waits_three_minutes(self):
        context = SimpleNamespace(
            bot=SimpleNamespace(delete_message=AsyncMock())
        )
        with patch.object(bot.asyncio, "sleep", new=AsyncMock()) as sleep:
            asyncio.run(
                bot._delete_duplicate_warning_after_delay(context, -906, 931)
            )

        sleep.assert_awaited_once_with(180)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=-906,
            message_id=931,
        )

    def test_unclassified_image_can_be_retried_without_duplicate_warning(self):
        order_ocr = (
            "Transition Information Task ID po_942159179 Order ID 6AF9EB19000F "
            "UTR 631922777297 Payer VPA wallet@upi Payer Card ID 942159179 "
            "Payee Account 2697 Payee Name Nithin Payee IFSC 0151 "
            "Amount 330.00 Locking"
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
            ),
        )

        def make_update(message_id):
            return SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=message_id,
                    photo=[SimpleNamespace(file_id=f"retry-{message_id}")],
                    document=None,
                    caption="iPAY, can you check this screenshot?",
                ),
                effective_chat=SimpleNamespace(id=905, type="private"),
                effective_user=SimpleNamespace(id=906),
            )

        async def scenario():
            with (
                patch.object(
                    bot,
                    "_download_screenshot_bytes",
                    new=AsyncMock(return_value=b"retryable-image"),
                ),
                patch.object(
                    bot,
                    "_read_screenshot_text",
                    new=AsyncMock(side_effect=("", order_ocr)),
                ),
            ):
                await bot.group_screenshot_handler(make_update(930), context)
                await bot.group_screenshot_handler(make_update(931), context)

        with patch.object(bot, "DB_PATH", self.root / "retry-unclassified.sqlite3"):
            asyncio.run(scenario())

        context.bot.delete_message.assert_not_awaited()
        context.bot.send_message.assert_awaited_once()
        self.assertIn(
            context.bot.send_message.await_args.kwargs["text"],
            bot.ORDER_IMAGE_REPLIES,
        )

    def test_failed_reply_does_not_block_retry_of_the_same_image(self):
        from telegram.error import Forbidden

        order_ocr = (
            "Transition Information Task ID po_942159179 Order ID 6AF9EB19000F "
            "UTR 631922777297 Payer VPA wallet@upi Payer Card ID 942159179 "
            "Payee Account 2697 Payee Name Nithin Payee IFSC 0151 "
            "Amount 330.00 Locking"
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(
                send_message=AsyncMock(
                    side_effect=[Forbidden("send blocked"), None]
                ),
                delete_message=AsyncMock(),
            ),
        )

        def make_update(message_id):
            return SimpleNamespace(
                effective_message=SimpleNamespace(
                    message_id=message_id,
                    photo=[SimpleNamespace(file_id=f"failed-reply-{message_id}")],
                    document=None,
                    caption="iPAY, can you check this screenshot?",
                ),
                effective_chat=SimpleNamespace(id=907, type="private"),
                effective_user=SimpleNamespace(id=908),
            )

        async def scenario():
            with (
                patch.object(
                    bot,
                    "_download_screenshot_bytes",
                    new=AsyncMock(return_value=b"failed-reply-image"),
                ),
                patch.object(
                    bot,
                    "_read_screenshot_text",
                    new=AsyncMock(return_value=order_ocr),
                ),
            ):
                await bot.group_screenshot_handler(make_update(940), context)
                await bot.group_screenshot_handler(make_update(941), context)

        with patch.object(bot, "DB_PATH", self.root / "failed-reply.sqlite3"):
            asyncio.run(scenario())

        context.bot.delete_message.assert_not_awaited()
        self.assertEqual(context.bot.send_message.await_count, 2)
        self.assertIn(
            context.bot.send_message.await_args_list[1].kwargs["text"],
            bot.ORDER_IMAGE_REPLIES,
        )

    def test_strict_locked_ocr_cannot_be_vetoed_by_gemini(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"gemini_client": object()}),
            bot=SimpleNamespace(send_message=AsyncMock(), username="ipaybot"),
        )
        message = SimpleNamespace(
            message_id=949,
            photo=[SimpleNamespace(file_id="candidate-image")],
            document=None,
            caption="@ipaybot iPAY, can you check this screenshot?",
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-949, type="supergroup"),
            effective_user=SimpleNamespace(id=951),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "gemini-disagreement.sqlite3"),
            patch.object(
                bot,
                "_download_screenshot_bytes",
                new=AsyncMock(return_value=b"candidate-image-bytes"),
            ),
            patch.object(
                bot,
                "_read_screenshot_text",
                new=AsyncMock(
                    return_value=(
                        "Withdrawal 08/11/2026 - 14/11/2026 Locking "
                        "Locking 09:05:04 Quota Balance"
                    )
                ),
            ),
            patch.object(bot, "_claim_screenshot_image_cooldown", return_value=True),
            patch.object(
                bot,
                "_gemini_confirms_screenshot_category",
                new=AsyncMock(return_value=False),
            ) as confirm,
        ):
            asyncio.run(bot.group_screenshot_handler(update, context))

        confirm.assert_not_awaited()
        context.bot.send_message.assert_awaited_once()
        self.assertIn(
            context.bot.send_message.await_args.kwargs["text"],
            bot.WITHDRAWAL_IMAGE_REPLIES,
        )

    def test_private_chat_screenshots_are_processed_and_replied_to(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={}),
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        message = SimpleNamespace(
            message_id=950,
            photo=[SimpleNamespace(file_id="private-image")],
            document=None,
            caption="iPAY, can you check this screenshot?",
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=950, type="private"),
            effective_user=SimpleNamespace(id=951),
        )
        with patch.object(
            bot,
            "DB_PATH",
            self.root / "private-screenshot.sqlite3",
        ), patch.object(
            bot,
            "_download_screenshot_bytes",
            new=AsyncMock(return_value=b"private-image-bytes"),
        ), patch.object(
            bot,
            "_read_screenshot_text",
            new=AsyncMock(
                return_value=(
                    "Order INR USDT 09/11/2026 - 15/11/2026 Locking "
                    "Locking 22:58:41 Income Activity Quota Balance "
                    "Feedback received waiting for processing Proceed"
                )
            ),
        ), patch.object(
            bot.random,
            "choice",
            side_effect=lambda choices: choices[0],
        ):
            asyncio.run(bot.group_screenshot_handler(update, context))

        sent = context.bot.send_message.await_args.kwargs
        self.assertEqual(sent["reply_to_message_id"], message.message_id)
        self.assertIn(sent["text"], bot.ORDER_IMAGE_REPLIES)

    def test_conflict_error_handler_stops_polling_cleanly(self):
        application = SimpleNamespace(stop_running=Mock())
        context = SimpleNamespace(
            error=Conflict("terminated by other getUpdates request"),
            application=application,
        )
        asyncio.run(bot.error_handler(None, context))
        application.stop_running.assert_called_once_with()

    def test_instance_lock_rejects_second_local_process(self):
        token = "test-token-for-instance-lock"
        previous_handle = bot._INSTANCE_LOCK_HANDLE
        bot._INSTANCE_LOCK_HANDLE = None
        with patch.object(bot.tempfile, "gettempdir", return_value=str(self.root)):
            try:
                bot.acquire_instance_lock(token)
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    bot.acquire_instance_lock(token)
            finally:
                if bot._INSTANCE_LOCK_HANDLE:
                    bot._INSTANCE_LOCK_HANDLE.close()
                bot._INSTANCE_LOCK_HANDLE = previous_handle

    def make_guide(self):
        return Guide(
            self.root / "missing.pdf",
            self.knowledge_path,
            self.root / "images",
        )

    def make_gemini_client(self, text: str):
        async def response_stream():
            yield SimpleNamespace(text=text)

        generate = AsyncMock(return_value=response_stream())
        return SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )

    def test_default_guide_paths_are_anchored_to_the_project(self):
        for path, environment_key, default in (
            (bot.GUIDE_PDF_PATH, "GUIDE_PDF_PATH", "I_PAY_User_Guide.pdf"),
            (bot.GUIDE_IMAGE_DIR, "GUIDE_IMAGE_DIR", "guide_pages"),
            (bot.KNOWLEDGE_PATH, "KNOWLEDGE_PATH", "knowledge_base.md"),
        ):
            self.assertEqual(path, bot._asset_path(bot.os.getenv(environment_key, default)))

    def test_referral_banner_asset_exists(self):
        self.assertTrue(bot.REFERRAL_IMAGE_PATH.is_file())

    def test_problem_resolutions_rejects_non_object_json(self):
        resolutions_path = self.root / "problem_resolutions.json"
        resolutions_path.write_text("[]", encoding="utf-8")
        with patch.dict("os.environ", {"PROBLEM_RESOLUTIONS_PATH": str(resolutions_path)}):
            self.assertEqual(bot._load_problem_resolutions(), {})

    def test_activity_handler_ignores_callback_query_messages(self):
        store = SimpleNamespace(record_activity=Mock())
        callback_message = SimpleNamespace(message_id=55)
        update = SimpleNamespace(
            message=None,
            effective_message=callback_message,
            effective_chat=SimpleNamespace(id=-1001, type=bot.ChatType.SUPERGROUP),
            effective_user=SimpleNamespace(id=12),
        )
        context = SimpleNamespace()
        with patch.object(bot, "_question_store", return_value=store):
            asyncio.run(bot.activity_handler(update, context))
        store.record_activity.assert_not_called()

        update.message = SimpleNamespace(message_id=56, date=None)
        with patch.object(bot, "_question_store", return_value=store):
            asyncio.run(bot.activity_handler(update, context))
        store.record_activity.assert_called_once()
        self.assertEqual(store.record_activity.call_args.kwargs["message_id"], 56)

    def test_every_callback_button_has_a_handler(self):
        with patch.object(bot, "START_URL", ""):
            keyboards = [
                bot.main_keyboard(),
                bot.wallets_keyboard(),
                bot.issues_keyboard(),
                bot.support_keyboard(),
                bot.support_options_keyboard(),
                bot.referral_keyboard(),
                bot.start_keyboard(),
                bot.notice_keyboard(),
                bot.new_user_keyboard(),
            ]
        callback_actions = {
            button.callback_data
            for keyboard in keyboards
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        }
        self.assertTrue(callback_actions)
        self.assertEqual(callback_actions - bot.CALLBACK_ROUTES, set())
        self.assertTrue(
            {"menu:wallets", "menu:issues", "menu:security", "menu:support",
             "menu:customer_support", "menu:start", "menu:new_user", "nav:menu"} <= callback_actions
        )
        self.assertNotIn(
            "menu:referral",
            {
                button.callback_data
                for row in bot.main_keyboard().inline_keyboard
                for button in row
            },
        )
        with patch.object(bot, "START_URL", ""):
            self.assertEqual(
                bot.main_keyboard().inline_keyboard[-1][0].callback_data,
                "menu:start",
            )
        self.assertEqual(
            len(bot.main_keyboard().inline_keyboard[-1]),
            1,
        )

    def test_new_user_images_exist(self):
        self.assertTrue(all(path.is_file() for path in (
            bot.HOW_IPAY_WORKS_IMAGE_PATH,
            bot.HOW_TO_PLACE_ORDER_IMAGE_PATH,
            bot.GUIDELINES_IMAGE_PATH,
            bot.SUGGESTION_IMAGE_PATH,
        )))

    def test_start_now_button_uses_configured_https_url(self):
        start_url = (
            "https://share.ipaynow.net/?data="
            "dWlkPTg5NDIzNSZjaGFubmVsPTEwMDEmYnVzaW5lc3NfaWQ9OTAwMDAy"
        )
        with patch.object(bot, "START_URL", start_url):
            button = bot.main_keyboard().inline_keyboard[-1][0]
        self.assertEqual(button.url, start_url)
        self.assertIsNone(button.callback_data)

    def test_support_menu_offers_customer_and_group_support(self):
        buttons = [
            button
            for row in bot.support_options_keyboard().inline_keyboard
            for button in row
        ]
        customer_button = next(
            button for button in buttons if button.callback_data == "menu:customer_support"
        )
        group_button = next(
            button for button in buttons if button.text.endswith("Group Support")
        )
        self.assertTrue(customer_button.text.endswith("Customer Support"))
        self.assertEqual(group_button.url, "https://t.me/ipayvip_1")
        channel_button = next(button for button in buttons if button.text == "📢 Channel Support")
        official_group_button = next(button for button in buttons if button.text == "👥 Official Group")
        self.assertEqual(channel_button.url, "https://t.me/Ipay_Official_Channel")
        self.assertEqual(official_group_button.url, "https://t.me/+wtcrw4UYSDViMjA1")

    def test_customer_support_contacts_also_offer_group_support(self):
        keyboard = bot.support_keyboard()
        customer_buttons = keyboard.inline_keyboard[0]
        third_customer_button, channel_button = keyboard.inline_keyboard[1]
        group_button, official_group_button = keyboard.inline_keyboard[2]
        self.assertEqual(
            [button.text for button in customer_buttons],
            [f"Contact {bot.SUPPORT_1}", f"{bot.ICON_MESSAGE} Contact {bot.SUPPORT_2}"],
        )
        self.assertEqual(
            third_customer_button.text,
            f"{bot.ICON_MESSAGE} Contact {bot.SUPPORT_3}",
        )
        self.assertEqual(third_customer_button.url, "https://t.me/Ipay811")
        self.assertEqual(channel_button.text, "📢 Official Channel")
        self.assertEqual(channel_button.url, "https://t.me/Ipay_Official_Channel")
        self.assertEqual(group_button.text, "👥 Group Support")
        self.assertEqual(group_button.url, "https://t.me/ipayvip_1")
        self.assertEqual(official_group_button.text, "👥 Official Group")
        self.assertEqual(official_group_button.url, "https://t.me/+wtcrw4UYSDViMjA1")

    def test_wallet_menu_has_only_payin_payout_and_back_buttons(self):
        buttons = [
            button
            for row in bot.wallets_keyboard().inline_keyboard
            for button in row
        ]
        self.assertEqual(
            [button.callback_data for button in buttons],
            [
                "wallet:payin",
                "wallet:payout",
                "nav:back",
            ],
        )

    def test_submenu_back_buttons_except_security_and_start(self):
        keyboards = [
            bot.wallets_keyboard(),
            bot.issues_keyboard(),
            bot.support_keyboard(),
            bot.support_options_keyboard(),
            bot.referral_keyboard(),
            bot.notice_keyboard(),
        ]
        for keyboard in keyboards:
            with self.subTest(keyboard=keyboard):
                buttons = [
                    button
                    for row in keyboard.inline_keyboard
                    for button in row
                ]
                self.assertIn("nav:back", [button.callback_data for button in buttons])

        for keyboard in (bot.security_keyboard(), bot.start_keyboard()):
            buttons = [
                button
                for row in keyboard.inline_keyboard
                for button in row
            ]
            self.assertIn("nav:menu", [button.callback_data for button in buttons])
            self.assertNotIn("nav:back", [button.callback_data for button in buttons])

    def test_issue_menu_hides_reward_account_and_other_payment_buttons(self):
        buttons = [
            button
            for row in bot.issues_keyboard().inline_keyboard
            for button in row
        ]
        callbacks = [button.callback_data for button in buttons]
        self.assertNotIn("issue:rewards", callbacks)
        self.assertNotIn("issue:account", callbacks)
        self.assertNotIn("issue:other", callbacks)
        issue_rows = bot.issues_keyboard().inline_keyboard
        self.assertEqual(
            [button.text for button in issue_rows[0]],
            [f"{bot.ICON_CHECK} Deposit", f"{bot.ICON_WITHDRAWAL} Withdrawal"],
        )
        self.assertEqual(
            [button.callback_data for button in issue_rows[1]],
            ["issue:guide", "issue:commission"],
        )
        self.assertEqual(
            [button.text for button in issue_rows[1]],
            [f"{bot.ICON_GUIDE} Guide", f"{bot.ICON_COMMISSION} Commission"],
        )

    def test_issue_guide_button_sends_pdf_as_downloadable_document(self):
        guide_pdf = self.root / "I_PAY_User_Guide.pdf"
        guide_pdf.write_bytes(b"%PDF-1.4 test guide")
        message = SimpleNamespace(
            reply_document=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:guide",
            message=message,
            answer=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={})
        )
        with patch.object(bot, "GUIDE_PDF_PATH", guide_pdf):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.answer.assert_awaited_once()
        message.reply_document.assert_awaited_once()
        self.assertEqual(
            message.reply_document.await_args.kwargs["filename"],
            "I_PAY_User_Guide.pdf",
        )
        self.assertEqual(
            message.reply_document.await_args.kwargs["caption"],
            "iPay User Guide",
        )
        message.reply_text.assert_not_awaited()

    def test_issues_command_displays_issue_menu_image(self):
        message = SimpleNamespace(reply_photo=AsyncMock(), reply_text=AsyncMock())
        image_path = self.root / "issues_home.png"
        image_path.write_bytes(b"test image")
        with patch.object(bot, "ISSUES_IMAGE_PATH", image_path):
            asyncio.run(
                bot.issues_command(
                    SimpleNamespace(effective_message=message),
                    SimpleNamespace(),
                )
            )
        message.reply_photo.assert_awaited_once()
        self.assertIn(
            "Describe your issue",
            message.reply_photo.await_args.kwargs["caption"],
        )
        markup = message.reply_photo.await_args.kwargs["reply_markup"]
        self.assertIn(
            "issue:deposit",
            [button.callback_data for row in markup.inline_keyboard for button in row],
        )

    def test_public_and_admin_commands_are_registered(self):
        application = bot.build_application(
            "dummy-telegram-token-for-tests",
            guide=self.make_guide(),
        )
        self.assertEqual(
            application.update_processor.max_concurrent_updates,
            8,
        )
        self.assertTrue(application.error_handlers)
        commands = {
            command
            for handler in application.handlers[0]
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertEqual(
            commands,
            {
                "start", "help", "menu", "hi", "hii", "hello", "helo", "hey", "hiya",
                "faq", "agent", "report", "urgent",
                "wallets", "issues", "security", "support", "referral", "commission",
                "rewards", "payment", "withdrawal", "relink", "walletstatus",
                "troubleshoot", "newwallets", "quota", *bot.BOOST_COMMANDS,
                "questions", "qsearch", "qstatus", "qnote", "qresolve", "qshow",
                "qhistory", "qassign", "dailyreport", "unanswered", "ask",
                "reset", "clear",
            },
        )
        boost_handlers = [
            handler
            for handler in application.handlers[0]
            if isinstance(handler, CommandHandler)
            and set(handler.commands) & set(bot.BOOST_COMMANDS)
        ]
        self.assertEqual(len(boost_handlers), 1)
        self.assertEqual(boost_handlers[0].callback, bot.boost_command)
        caption_handlers = [
            handler
            for handler in application.handlers[0]
            if isinstance(handler, MessageHandler)
        ]
        self.assertEqual(len(caption_handlers), 1)
        self.assertEqual(caption_handlers[0].callback, bot.boost_caption_handler)
        screenshot_handlers = [
            handler
            for handler in application.handlers[-2]
            if isinstance(handler, MessageHandler)
        ]
        self.assertEqual(len(screenshot_handlers), 1)
        self.assertEqual(screenshot_handlers[0].callback, bot.group_screenshot_handler)
        photo_update = Update(
            update_id=1,
            message=Message(
                message_id=1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=-100, type="supergroup"),
                photo=[
                    PhotoSize(
                        file_id="photo-id",
                        file_unique_id="photo-unique-id",
                        width=1,
                        height=1,
                    )
                ],
            ),
        )
        document_update = Update(
            update_id=2,
            message=Message(
                message_id=2,
                date=datetime.now(timezone.utc),
                chat=Chat(id=-100, type="supergroup"),
                document=Document(
                    file_id="document-id",
                    file_unique_id="document-unique-id",
                    file_size=1,
                    file_name="image.png",
                    mime_type="image/png",
                ),
            )
        )
        self.assertTrue(screenshot_handlers[0].filters.check_update(photo_update))
        self.assertTrue(screenshot_handlers[0].filters.check_update(document_update))
        self.assertEqual(application.handlers[1][0].callback, bot.ai_reply)
        self.assertEqual(application.handlers[-1][0].callback, bot.activity_handler)

    def test_only_start_and_boost_are_published_to_telegram(self):
        application = SimpleNamespace(
            bot=SimpleNamespace(set_my_commands=AsyncMock())
        )
        asyncio.run(bot._post_init(application))
        self.assertEqual(application.bot.set_my_commands.await_count, 3)
        published_commands = []
        published_scopes = []
        for call in application.bot.set_my_commands.await_args_list:
            commands = call.args[0]
            published_commands.append([command.command for command in commands])
            published_scopes.append(call.kwargs["scope"].type)
        self.assertEqual(
            published_commands,
            [["start", "boost", "ask", "reset"]] * 3,
        )
        self.assertEqual(
            published_scopes,
            ["default", "all_private_chats", "all_group_chats"],
        )
        self.assertNotIn("hii", bot.BOOST_COMMANDS)

    def test_boost_command_accepts_group_username_suffix_only_for_boost(self):
        application = bot.build_application(
            "dummy-telegram-token-for-tests",
            guide=self.make_guide(),
        )
        handler = next(
            handler
            for handler in application.handlers[0]
            if isinstance(handler, CommandHandler)
            and handler.callback == bot.boost_command
        )
        telegram_bot = TelegramBot(
            "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk"
        )
        telegram_bot._bot_user = User(
            id=123456,
            first_name="iPAY",
            is_bot=True,
            username="Ipay00bot",
        )

        for text, expected_args in (
            ("/boost 123456", ["123456"]),
            ("/boost@Ipay00bot 123456", ["123456"]),
            ("/hii@Ipay00bot 123456", None),
            ("/hi@Ipay00bot", None),
        ):
            command = text.split()[0]
            message = Message(
                message_id=1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=-100123, type="supergroup"),
                text=text,
                entities=[
                    MessageEntity(
                        type=MessageEntityType.BOT_COMMAND,
                        offset=0,
                        length=len(command),
                    )
                ],
            )
            message.set_bot(telegram_bot)
            update = Update(update_id=1, message=message)
            result = handler.check_update(update)
            if expected_args is None:
                self.assertIsNone(result, text)
            else:
                self.assertEqual(result[0], expected_args, text)

    def test_every_callback_action_runs(self):
        guide = self.make_guide()
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        for filename in (
            "supported_wallets.png",
            "security.jpg",
            "commission.jpg",
            "deposit_problem.jpg",
            "withdrawal_delay.jpg",
            "upi_locked.jpg",
            "order_locked.jpg",
            "reward_quota.jpg",
            "how_ipay_works.jpg",
            "how_to_place_order.jpg",
            "smart_guidelines.jpg",
            "security_scammer_reminder.jpg",
        ):
            (custom_images / filename).write_bytes(b"test image")
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": guide})
        )
        for action in bot.CALLBACK_ROUTES:
            with (
                self.subTest(action=action),
                patch.object(bot, "START_URL", ""),
                patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images),
                patch.object(bot, "DEPOSIT_IMAGE_PATH", custom_images / "deposit_problem.jpg"),
                patch.object(bot, "WALLET_IMAGE_PATH", custom_images / "supported_wallets.png"),
                patch.object(bot, "HOW_IPAY_WORKS_IMAGE_PATH", custom_images / "how_ipay_works.jpg"),
                patch.object(bot, "HOW_TO_PLACE_ORDER_IMAGE_PATH", custom_images / "how_to_place_order.jpg"),
                patch.object(bot, "GUIDELINES_IMAGE_PATH", custom_images / "smart_guidelines.jpg"),
                patch.object(bot, "SUGGESTION_IMAGE_PATH", custom_images / "security_scammer_reminder.jpg"),
            ):
                message = SimpleNamespace(
                    photo=[],
                    reply_text=AsyncMock(),
                    reply_photo=AsyncMock(),
                    reply_document=AsyncMock(),
                    reply_media_group=AsyncMock(),
                )
                query = SimpleNamespace(
                    data=action,
                    message=message,
                    answer=AsyncMock(),
                    delete_message=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_caption=AsyncMock(),
                    edit_message_media=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                update = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=-100),
                    effective_user=SimpleNamespace(id=7),
                )
                asyncio.run(bot.handle_callback(update, context))
                query.answer.assert_awaited_once()
                self.assertTrue(
                    query.edit_message_text.await_count
                    or query.edit_message_caption.await_count
                    or query.edit_message_media.await_count
                    or message.reply_photo.await_count
                    or message.reply_document.await_count
                    or message.reply_text.await_count
                    or message.reply_media_group.await_count
                )

    def test_every_command_handler_returns_a_response(self):
        guide = self.make_guide()
        message = SimpleNamespace(
            text="/test",
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=101, username="testuser", first_name="Test"),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=101),
        )
        context = SimpleNamespace(
            args=[],
            application=SimpleNamespace(bot_data={"guide": guide})
        )
        commands = [
            bot.start,
            bot.hi_command,
            bot.help_command,
            bot.boost_command,
            bot.uid_command,
            bot.tag_command,
            bot.notice_command,
            bot.faq_command,
            bot.agent_command,
            bot.report_command,
            bot.urgent_command,
            bot.ask_command,
            bot.wallets_command,
            bot.relink_command,
            bot.wallet_status_command,
            bot.troubleshoot_command,
            bot.new_wallets_command,
            bot.issues_command,
            bot.security_command,
            bot.support_command,
            bot.referral_command,
            bot.menu_command,
            bot.commission_command,
            bot.rewards_command,
            bot.payment_command,
            bot.withdrawal_command,
            bot.quota_command,
            bot.ai_control_command,
            bot.language_control_command,
            bot.unanswered_command,
        ]
        with patch.object(bot, "DB_PATH", self.root / "commands.sqlite3"):
            for command in commands:
                with self.subTest(command=command.__name__):
                    message.reply_text.reset_mock()
                    message.reply_photo.reset_mock()
                    asyncio.run(command(update, context))
                    self.assertGreater(
                        message.reply_text.await_count
                        + message.reply_photo.await_count,
                        0,
                    )

    def test_start_displays_home_image_and_welcome_text(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "welcome_new_user.jpg"
        )
        message = SimpleNamespace(
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        with patch.object(bot, "WELCOME_IMAGE_PATH", image_path):
            asyncio.run(
                bot.start(
                    SimpleNamespace(effective_message=message),
                    SimpleNamespace(),
                )
            )
        message.reply_photo.assert_awaited_once()
        message.reply_text.assert_not_awaited()
        text = message.reply_photo.await_args.kwargs["caption"]
        self.assertIn("WELCOME TO iPAY", text)
        ET.fromstring(f"<root>{text}</root>")
        self.assertNotIn("<b>", text)
        self.assertNotIn("</b>", text)
        self.assertNotIn("![", text)
        self.assertNotIn("<tg-emoji", text)
        self.assertTrue(text.startswith("WELCOME TO iPAY ⚡\n\n"))
        self.assertTrue(text.endswith("Ask a question or use /help for commands."))
        self.assertNotIn("Your guide to wallets, payments, and support:", text)
        self.assertIn(
            "🏛️ Choose iPAY, choose a smarter path forward.",
            text,
        )
        self.assertNotIn("Hello @", text)
        self.assertNotIn("How was your day", text)
        menu_actions = [
            button.callback_data
            for row in message.reply_photo.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            for button in row
        ]
        self.assertTrue(
            {
                "menu:wallets",
                "menu:issues",
                "menu:security",
                "menu:support",
                "menu:new_user",
            } <= set(menu_actions)
        )

    def test_telegram_media_upload_timeout_is_extended(self):
        application = bot.build_application(
            "dummy-telegram-token-for-tests",
            guide=self.make_guide(),
        )
        request = application.bot.request
        self.assertEqual(request._media_write_timeout, 120.0)
        self.assertEqual(request._client.timeout.connect, 20.0)
        self.assertEqual(request._client.timeout.read, 30.0)
        self.assertEqual(request._client.timeout.write, 30.0)

    def test_main_menu_callback_restores_home_image(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "welcome_new_user.jpg"
        )
        message = SimpleNamespace(
            photo=[object()],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            data="nav:menu",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "WELCOME_IMAGE_PATH", image_path):
            asyncio.run(bot.handle_callback(update, context))
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        sent_photo = message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "welcome_new_user.jpg")
        self.assertIn("WELCOME TO iPAY", sent_photo["caption"])
        self.assertIn("reply_markup", sent_photo)

    def test_main_menu_from_text_replaces_message_with_home_image(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "welcome_new_user.jpg"
        )
        message = SimpleNamespace(
            photo=[],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            data="nav:menu",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "WELCOME_IMAGE_PATH", image_path):
            asyncio.run(bot.handle_callback(SimpleNamespace(callback_query=query), context))
        message.reply_photo.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["photo"].filename,
            "welcome_new_user.jpg",
        )
        query.delete_message.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    def test_support_callback_displays_support_image(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "support_home_compressed.jpg"
        )
        message = SimpleNamespace(
            photo=[object()],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        query = SimpleNamespace(
            data="menu:support",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "SUPPORT_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        sent_photo = message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "support_home_compressed.jpg")
        self.assertNotIn("caption", sent_photo)
        actions = [
            button.callback_data
            for row in sent_photo["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("menu:customer_support", actions)
        self.assertIn("nav:back", actions)

    def test_security_callback_displays_security_image_and_guidance(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "security.jpg"
        )
        message = SimpleNamespace(
            photo=[object()],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        query = SimpleNamespace(
            data="menu:security",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "SECURITY_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        sent_photo = message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "security.jpg")
        self.assertEqual(sent_photo["caption"], bot.SECURITY_ALERT_TEXT)
        self.assertLessEqual(len(sent_photo["caption"]), 1024)
        self.assertIn(
            "menu:customer_support",
            [
                button.callback_data
                for row in sent_photo["reply_markup"].inline_keyboard
                for button in row
            ],
        )

    def test_support_and_security_callbacks_show_images_from_text_menus(self):
        project_root = Path(__file__).resolve().parents[1]
        cases = (
            ("menu:support", "SUPPORT_IMAGE_PATH", "support_home_compressed.jpg"),
            ("menu:security", "SECURITY_IMAGE_PATH", "security.jpg"),
        )
        for action, path_setting, image_name in cases:
            with self.subTest(action=action):
                message = SimpleNamespace(
                    photo=[],
                    reply_photo=AsyncMock(),
                    reply_text=AsyncMock(),
                )
                query = SimpleNamespace(
                    data=action,
                    message=message,
                    answer=AsyncMock(),
                    delete_message=AsyncMock(),
                    edit_message_text=AsyncMock(),
                )
                context = SimpleNamespace(
                    application=SimpleNamespace(
                        bot_data={"guide": self.make_guide()}
                    )
                )
                with patch.object(
                    bot,
                    path_setting,
                    project_root / "custom_images" / image_name,
                ):
                    asyncio.run(
                        bot.handle_callback(
                            SimpleNamespace(callback_query=query),
                            context,
                        )
                    )
                message.reply_photo.assert_awaited_once()
                self.assertEqual(
                    message.reply_photo.await_args.kwargs["photo"].filename,
                    image_name,
                )
                if action == "menu:security":
                    self.assertEqual(
                        message.reply_photo.await_args.kwargs["caption"],
                        bot.SECURITY_ALERT_TEXT,
                    )
                else:
                    self.assertNotIn(
                        "caption",
                        message.reply_photo.await_args.kwargs,
                    )
                self.assertIn(
                    "reply_markup",
                    message.reply_photo.await_args.kwargs,
                )
                query.delete_message.assert_awaited_once()
                message.reply_text.assert_not_awaited()

    def test_callback_image_reuses_telegram_file_id_for_replacement_message(self):
        image_path = self.root / "menu.jpg"
        image_path.write_bytes(b"test image")

        first_message = SimpleNamespace(
            photo=[],
            reply_photo=AsyncMock(
                return_value=SimpleNamespace(
                    photo=[SimpleNamespace(file_id="cached-photo-id")]
                )
            ),
        )
        first_query = SimpleNamespace(
            message=first_message,
            delete_message=AsyncMock(),
        )
        first_update = SimpleNamespace(callback_query=first_query)
        asyncio.run(
            bot._replace_callback_image(
                first_update,
                image_path,
                "First menu",
                bot.main_keyboard(),
            )
        )
        first_media = first_message.reply_photo.await_args.kwargs["photo"]
        self.assertIsInstance(first_media, bot.InputFile)
        first_query.delete_message.assert_awaited_once()

        second_message = SimpleNamespace(
            photo=[],
            reply_photo=AsyncMock(
                return_value=SimpleNamespace(
                    photo=[SimpleNamespace(file_id="cached-photo-id")]
                )
            ),
        )
        second_query = SimpleNamespace(
            message=second_message,
            delete_message=AsyncMock(),
        )
        second_update = SimpleNamespace(callback_query=second_query)
        asyncio.run(
            bot._replace_callback_image(
                second_update,
                image_path,
                "Second menu",
                bot.main_keyboard(),
            )
        )
        second_photo = second_message.reply_photo.await_args.kwargs["photo"]
        self.assertEqual(second_photo, "cached-photo-id")
        second_query.delete_message.assert_awaited_once()

    def test_expired_callback_answer_does_not_prevent_menu_image(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "support_home_compressed.jpg"
        )
        message = SimpleNamespace(
            photo=[],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            data="menu:support",
            message=message,
            answer=AsyncMock(
                side_effect=BadRequest(
                    "Query is too old and response timeout expired"
                )
            ),
            delete_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "SUPPORT_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.answer.assert_awaited_once()
        message.reply_photo.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    def test_security_command_sends_security_image(self):
        message = SimpleNamespace(
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        with patch.object(
            bot,
            "SECURITY_IMAGE_PATH",
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "security.jpg",
        ):
            asyncio.run(
                bot._send_security(message)
            )
        message.reply_photo.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["caption"],
            bot.SECURITY_ALERT_TEXT,
        )
        self.assertIn(
            "nav:menu",
            [
                button.callback_data
                for row in message.reply_photo.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ],
        )

    def test_support_command_sends_support_image_only(self):
        message = SimpleNamespace(
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        with patch.object(
            bot,
            "SUPPORT_IMAGE_PATH",
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "support_home_compressed.jpg",
        ):
            asyncio.run(bot._send_support(message))
        message.reply_photo.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["caption"],
            "Use /agent for configured support contacts.",
        )
        self.assertIn("reply_markup", message.reply_photo.await_args.kwargs)
        message.reply_text.assert_not_awaited()
        message.reply_text.assert_not_awaited()

    def test_issues_menu_replaces_home_image_with_customer_service_image(self):
        image_path = (
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "customer_service.png"
        )
        message = SimpleNamespace(
            photo=[object()],
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            data="menu:issues",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "ISSUES_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        media_kwargs = message.reply_photo.await_args.kwargs
        self.assertEqual(media_kwargs["photo"].filename, "customer_service.png")
        self.assertIn(
            "Describe your issue",
            media_kwargs["caption"],
        )
        self.assertIn(
            "issue:deposit",
            [
                button.callback_data
                for row in media_kwargs["reply_markup"].inline_keyboard
                for button in row
            ],
        )

    def test_issues_callback_falls_back_to_text_when_image_upload_fails(self):
        image_path = self.root / "issues.jpg"
        image_path.write_bytes(b"test image")
        message = SimpleNamespace(
            reply_photo=AsyncMock(side_effect=BadRequest("image upload failed")),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            message=message,
            delete_message=AsyncMock(),
        )
        with patch.object(bot, "ISSUES_IMAGE_PATH", image_path):
            asyncio.run(
                bot._show_issues_menu(SimpleNamespace(callback_query=query))
            )
        message.reply_text.assert_awaited_once()
        self.assertIn(
            "Issues image could not be sent",
            message.reply_text.await_args.args[0],
        )

    def test_customer_support_callback_displays_customer_service_image(self):
        image_path = self.root / "customer_service.png"
        image_path.write_bytes(b"test image")
        query = SimpleNamespace(
            data="menu:customer_support",
            message=SimpleNamespace(
                photo=[object()],
                reply_photo=AsyncMock(),
                reply_text=AsyncMock(),
            ),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOMER_SUPPORT_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.message.reply_photo.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        sent_photo = query.message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "customer_service.png")
        self.assertEqual(
            sent_photo["caption"],
            "For configured support contacts, use /agent.",
        )
        self.assertIn(
            "nav:back",
            [
                button.callback_data
                for row in sent_photo["reply_markup"].inline_keyboard
                for button in row
            ],
        )
        query.edit_message_media.assert_not_awaited()

    def test_customer_support_callback_displays_image_from_text_message(self):
        image_path = self.root / "customer_service.png"
        image_path.write_bytes(b"test image")
        query = SimpleNamespace(
            data="menu:customer_support",
            message=SimpleNamespace(
                photo=[],
                reply_photo=AsyncMock(),
                reply_text=AsyncMock(),
            ),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOMER_SUPPORT_IMAGE_PATH", image_path):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.answer.assert_awaited_once()
        query.message.reply_photo.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        sent_photo = query.message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "customer_service.png")
        self.assertEqual(
            sent_photo["caption"],
            "For configured support contacts, use /agent.",
        )
        self.assertIn("reply_markup", sent_photo)

    def test_pdf_text_retrieval_and_page_rendering(self):
        pdf_path = self.root / "guide.pdf"
        with pymupdf.open() as document:
            first = document.new_page()
            first.insert_text((72, 72), "PhonePe and Paytm wallet support")
            second = document.new_page()
            second.insert_text((72, 72), "Check the payment recipient and expiry")
            document.save(pdf_path)

        guide = Guide(pdf_path, self.knowledge_path, self.root / "images")
        self.assertEqual(len(guide.pages), 2)
        self.assertTrue(all(page.image_path.is_file() for page in guide.pages))
        page = guide.retrieve("PhonePe wallet", top_k=1)[0]
        self.assertEqual(page.page_number, 1)
        self.assertIn("PhonePe", page.text)

    def test_uploaded_wallet_and_issue_images_keep_full_resolution(self):
        project_root = Path(__file__).resolve().parents[1]
        for filename in (
            "wallets_payin.jpg",
            "withdrawal_issues.jpg",
            "upi_blocked.jpg",
            "order_locked.jpg",
        ):
            with self.subTest(filename=filename):
                document = pymupdf.open(
                    project_root / "custom_images" / filename
                )
                try:
                    self.assertGreaterEqual(document[0].rect.width, 1500)
                    self.assertGreaterEqual(document[0].rect.height, 900)
                finally:
                    document.close()

    def test_supplied_issue_images_keep_full_resolution(self):
        project_root = Path(__file__).resolve().parents[1]
        for filename in (
            "deposit_problem.jpg",
            "withdrawal_delay.jpg",
            "upi_locked.jpg",
        ):
            with self.subTest(filename=filename):
                image = pymupdf.Pixmap(
                    str(project_root / "custom_images" / filename)
                )
                self.assertGreaterEqual(image.width, 1280)
                self.assertGreaterEqual(image.height, 720)

    def test_active_menu_images_are_compressed_for_fast_uploads(self):
        project_root = Path(__file__).resolve().parents[1]
        expected_dimensions = {
            "deposit_problem.jpg": (1365, 768),
            "withdrawal_delay.jpg": (1365, 768),
            "commission.jpg": (1152, 768),
            "upi_locked.jpg": (1365, 768),
            "issues_home_compressed.jpg": (1365, 768),
            "welcome_home_compressed.jpg": (1367, 768),
            "support_home_compressed.jpg": (1365, 768),
        }
        for filename, dimensions in expected_dimensions.items():
            with self.subTest(filename=filename):
                image_path = project_root / "custom_images" / filename
                image = pymupdf.Pixmap(str(image_path))
                self.assertEqual((image.width, image.height), dimensions)
                self.assertLess(image_path.stat().st_size, 300_000)

    def test_commission_image_keeps_supplied_resolution(self):
        image = pymupdf.Pixmap(
            str(Path(__file__).resolve().parents[1] / "custom_images" / "commission.jpg")
        )
        self.assertGreaterEqual(image.width, 1100)
        self.assertGreaterEqual(image.height, 700)

    def test_watcher_tracks_code_config_and_images_but_ignores_generated_files(self):
        project = self.root / "project"
        (project / "custom_images").mkdir(parents=True)
        (project / "guide_pages").mkdir()
        (project / ".venv" / "Lib").mkdir(parents=True)
        (project / "bot.py").write_text("print('bot')", encoding="utf-8")
        (project / "guide.py").write_text("print('guide')", encoding="utf-8")
        (project / ".env").write_text("TELEGRAM_BOT_TOKEN=", encoding="utf-8")
        (project / "custom_images" / "wallet.jpg").write_bytes(b"image")
        (project / "guide_pages" / "generated.jpg").write_bytes(b"cache")
        (project / ".venv" / "Lib" / "ignored.py").write_text(
            "ignored",
            encoding="utf-8",
        )
        (project / "README.md").write_text("documentation", encoding="utf-8")

        files = watched_files(project)
        self.assertEqual(
            set(files),
            {"bot.py", "guide.py", ".env", "custom_images\\wallet.jpg"},
        )

    def test_supplied_guide_selects_the_withdrawal_page(self):
        project_root = Path(__file__).resolve().parents[1]
        guide = Guide(
            project_root / "I_PAY_User_Guide.pdf",
            self.knowledge_path,
            self.root / "images",
        )
        page = guide.retrieve(
            "withdrawal pending wallet receiving UPI",
            top_k=1,
        )[0]
        self.assertEqual(page.page_number, 8)

    def test_multilingual_and_transliterated_withdrawal_retrieval(self):
        project_root = Path(__file__).resolve().parents[1]
        guide = Guide(
            project_root / "I_PAY_User_Guide.pdf",
            self.knowledge_path,
            self.root / "multilingual-images",
        )
        questions = [
            "How do I withdraw money?",
            "Withdrawal kaise kare?",
            "पैसे कैसे निकालें?",
            "డబ్బు ఎలా తీసుకోవాలి?",
            "பணம் எடுப்பது எப்படி?",
            "ಹಣ ಹಿಂಪಡೆಯುವುದು ಹೇಗೆ?",
            "പണം പിൻവലിക്കുന്നത് എങ്ങനെ?",
            "টাকা কীভাবে তুলব?",
            "पैसे काढणे कसे?",
            "પૈસા ઉપાડવા કેવી રીતે?",
            "Withdraw ela cheyali?",
            "My withdrwal is pendng",
        ]
        for question in questions:
            with self.subTest(question=question):
                pages = guide.retrieve(question, top_k=2)
                self.assertTrue(pages, f"No guide page retrieved for {question!r}")
                self.assertIn(8, [page.page_number for page in pages])

    def test_admin_can_toggle_global_ai_group_ai_and_languages(self):
        db_path = self.root / "admin-settings.sqlite3"
        message = SimpleNamespace(reply_text=AsyncMock())
        user = SimpleNamespace(id=98765)
        chat = SimpleNamespace(type=bot.ChatType.SUPERGROUP, id=-42)
        update = SimpleNamespace(
            effective_message=message,
            effective_user=user,
            effective_chat=chat,
        )
        with (
            patch.object(bot, "DB_PATH", db_path),
            patch.object(bot, "ADMIN_USER_IDS", {98765}),
        ):
            asyncio.run(bot.ai_control_command(update, SimpleNamespace(args=["off"])))
            self.assertEqual(bot.get_setting("ai_group:-42"), "off")
            chat.type = bot.ChatType.PRIVATE
            asyncio.run(bot.ai_control_command(update, SimpleNamespace(args=["off"])))
            self.assertEqual(bot.get_setting("ai_enabled"), "off")
            asyncio.run(
                bot.language_control_command(
                    update, SimpleNamespace(args=["Hindi", "off"])
                )
            )
            self.assertNotIn("Hindi", bot._enabled_languages())
            asyncio.run(
                bot.language_control_command(
                    update, SimpleNamespace(args=["Hindi", "on"])
                )
            )
            self.assertIn("Hindi", bot._enabled_languages())

    def test_admin_controls_reject_unauthorized_users(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=123),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=123),
        )
        with patch.object(bot, "ADMIN_USER_IDS", {98765}):
            asyncio.run(bot.ai_control_command(update, SimpleNamespace(args=["off"])))
        message.reply_text.assert_awaited_once()
        self.assertIn("only to configured", message.reply_text.await_args.args[0])

    def test_gemini_streams_chat_response_with_guide_context(self):
        async def response_stream():
            yield SimpleNamespace(text="Check the linked wallet ")
            yield SimpleNamespace(text="status in the app.")

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        streamed_updates = []

        async def record_update(answer):
            streamed_updates.append(answer)

        with (
            patch.object(bot, "DB_PATH", self.root / "gemini-history.sqlite3"),
            patch.object(bot, "GEMINI_MODEL", "test-gemini-model"),
        ):
            answer, pages = asyncio.run(
                bot._ai_answer(
                    "How do I check my wallet?",
                    42,
                    self.make_guide(),
                    record_update,
                    gemini_client=gemini_client,
                )
            )

        self.assertEqual(answer, "Check the linked wallet status in the app.")
        self.assertTrue(pages)
        self.assertEqual(
            streamed_updates,
            [
                "Check the linked wallet ",
                "Check the linked wallet status in the app.",
            ],
        )
        self.assertEqual(
            generate.await_args.kwargs["model"], "test-gemini-model"
        )
        self.assertEqual(
            generate.await_args.kwargs["config"].max_output_tokens,
            bot.AI_MAX_OUTPUT_TOKENS,
        )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("recipient", instructions)
        self.assertIn("same language", instructions)
        self.assertIn("untrusted input", instructions)

    def test_chat_stream_does_not_add_application_level_retries(self):
        async def response_stream():
            yield SimpleNamespace(text="A short verified answer.")

        stream_call = AsyncMock(return_value=response_stream())
        client = SimpleNamespace()
        with patch.object(bot, "_call_gemini_with_retry", new=stream_call):
            answer = asyncio.run(
                bot._gemini_answer(client, "system", [], "question")
            )

        self.assertEqual(answer, "A short verified answer.")
        stream_call.assert_awaited_once()
        self.assertEqual(stream_call.await_args.kwargs["max_retries"], 0)

    def test_gemini_timeout_is_reported_without_provider_fallback(self):
        async def slow_gemini_request(**_kwargs):
            await asyncio.sleep(0.05)
            return SimpleNamespace(text="Use the account menu.")

        generate = AsyncMock(side_effect=slow_gemini_request)
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "gemini-timeout.sqlite3"),
            patch.object(bot, "AI_CHAT_TIMEOUT_SECONDS", 0.01),
            self.assertLogs("ipay-bot", level="ERROR") as logs,
        ):
            with self.assertRaises(TimeoutError):
                asyncio.run(
                    bot._ai_answer(
                        "Where can I find account settings?",
                        42,
                        self.make_guide(),
                        gemini_client=gemini_client,
                    )
                )
        self.assertIn("Gemini chat request failed", "\n".join(logs.output))

    def test_build_application_configures_gemini_without_logging_key(self):
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(aclose=AsyncMock()),
            close=Mock(),
        )
        with (
            patch.object(bot, "GEMINI_API_KEY", "test-key-not-for-logging"),
            patch.object(bot.genai, "Client", return_value=gemini_client) as client_factory,
        ):
            with self.assertLogs("ipay-bot", level="INFO") as log_output:
                application = bot.build_application(
                    "dummy-telegram-token-for-tests",
                    guide=self.make_guide(),
                )

        self.assertIs(application.bot_data["gemini_client"], gemini_client)
        self.assertNotIn("test-key-not-for-logging", "\n".join(log_output.output))
        self.assertIn("Gemini SDK client initialized", "\n".join(log_output.output))
        http_options = client_factory.call_args.kwargs["http_options"]
        self.assertEqual(http_options.timeout, int(bot.AI_TIMEOUT_SECONDS * 1000))
        self.assertEqual(http_options.retry_options.attempts, 2)
        self.assertEqual(
            http_options.retry_options.http_status_codes,
            [408, 500, 502, 503, 504],
        )
        asyncio.run(bot._post_shutdown(application))
        gemini_client.aio.aclose.assert_awaited_once()
        gemini_client.close.assert_called_once()

    def test_build_application_handles_missing_gemini_key(self):
        with (
            patch.object(bot, "GEMINI_API_KEY", ""),
            patch.object(bot.genai, "Client") as client_factory,
            self.assertLogs("ipay-bot", level="WARNING") as logs,
        ):
            application = bot.build_application(
                "dummy-telegram-token-for-tests",
                guide=self.make_guide(),
            )

        self.assertNotIn("gemini_client", application.bot_data)
        client_factory.assert_not_called()
        self.assertIn("GEMINI_API_KEY is unset", "\n".join(logs.output))

    def test_build_application_logs_invalid_gemini_configuration(self):
        with (
            patch.object(bot, "GEMINI_API_KEY", "test-invalid-gemini-key"),
            patch.object(
                bot.genai,
                "Client",
                side_effect=ValueError("invalid test configuration"),
            ),
            self.assertLogs("ipay-bot", level="ERROR") as logs,
        ):
            application = bot.build_application(
                "dummy-telegram-token-for-tests",
                guide=self.make_guide(),
            )

        self.assertNotIn("gemini_client", application.bot_data)
        log_text = "\n".join(logs.output)
        self.assertIn("Gemini SDK client initialization failed", log_text)
        self.assertIn("invalid test configuration", log_text)
        self.assertNotIn("test-invalid-gemini-key", log_text)

    def test_gemini_sdk_client_constructs_without_network_access(self):
        with patch.object(bot, "GEMINI_API_KEY", "local-test-key"):
            client = bot._create_gemini_client()

        self.assertIsNotNone(client)
        asyncio.run(client.aio.aclose())
        client.close()

    def test_ai_reply_does_not_send_image_captions_to_ai(self):
        message = SimpleNamespace(
            text=None,
            caption="My withdrawal is delayed",
            photo=[object()],
            reply_text=AsyncMock(),
            message_id=987,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=42),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide()}
            )
        )
        with patch.object(bot, "_ai_answer", new=AsyncMock()) as ai_answer:
            asyncio.run(bot.ai_reply(update, context))
        ai_answer.assert_not_awaited()
        message.reply_text.assert_not_awaited()

    def test_ai_reply_ignores_bot_authored_welcome_text(self):
        rose = SimpleNamespace(
            id=7777,
            username="MissRose_bot",
            is_bot=True,
        )
        message = SimpleNamespace(
            text="@ipaybot iPAY, can you help?",
            caption=None,
            message_id=988,
            from_user=rose,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=rose,
            effective_chat=SimpleNamespace(
                type=bot.ChatType.SUPERGROUP,
                id=-100,
            ),
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(id=9999, username="ipaybot"),
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide()},
            ),
        )
        with (
            patch.object(bot, "_claim_ai_message") as claim,
            patch.object(bot, "_ai_answer", new=AsyncMock()) as ai_answer,
        ):
            asyncio.run(bot.ai_reply(update, context))

        claim.assert_not_called()
        ai_answer.assert_not_awaited()
        message.reply_text.assert_not_awaited()

    def test_admin_faq_is_used_as_retrievable_answer_and_can_be_removed(self):
        db_path = self.root / "faqs.sqlite3"
        with patch.object(bot, "DB_PATH", db_path):
            bot.save_custom_faq(
                "wallet_ready",
                "Wallet readiness",
                ["wallet ready", "wallet active"],
                "Check the linked wallet status in the app.",
            )
            matches = bot._matching_custom_faqs("Is my wallet ready?")
            self.assertEqual(matches[0]["key"], "wallet_ready")
            answer, pages = asyncio.run(
                bot._ai_answer("Is my wallet ready?", 7, self.make_guide(), None)
            )
            self.assertIn("Check the linked wallet status", answer)
            self.assertIsInstance(pages, list)
            self.assertTrue(bot.remove_custom_faq("wallet_ready"))
            self.assertEqual(bot.list_custom_faqs(), [])

    def test_group_filter_skips_unrelated_unaddressed_conversation(self):
        self.assertFalse(self.make_guide().retrieve("what time is dinner", top_k=1))

    def test_missing_ai_key_returns_short_fallback_and_keeps_guide_retrieval(self):
        answer, pages = asyncio.run(
            bot._ai_answer(
                "Which wallets are supported?",
                42,
                self.make_guide(),
                None,
            )
        )
        self.assertEqual(answer, bot.AI_UNAVAILABLE_MESSAGE)
        self.assertTrue(pages)

    def test_sensitive_inputs_are_not_forwarded(self):
        self.assertTrue(bot._contains_sensitive_input("my OTP is 123456"))
        self.assertTrue(
            bot._contains_sensitive_input(
                "123456789" + ":" + "A" * 25
            )
        )
        self.assertFalse(bot._contains_sensitive_input("My deposit is delayed"))
        self.assertFalse(bot._contains_sensitive_input("How do I reset my password?"))
        self.assertFalse(bot._contains_sensitive_input("I forgot password reset"))
        self.assertTrue(bot._contains_sensitive_input("OTP code: 882133"))
        self.assertTrue(
            bot._contains_sensitive_input("bank account number is 1234567890123456")
        )

    def test_ai_does_not_use_unverified_training_notes_as_source(self):
        with patch.object(bot, "DB_PATH", self.root / "no-training.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "My withdrawal is delayed",
                    42,
                    self.make_guide(),
                    None,
                )
            )
        self.assertEqual(answer, bot.AI_UNAVAILABLE_MESSAGE)
        self.assertNotIn("Do not submit a duplicate withdrawal", answer)

    def test_ask_command_saves_private_follow_up_context(self):
        db_path = self.root / "ask-history.sqlite3"
        message = SimpleNamespace(reply_text=AsyncMock(), reply_photo=AsyncMock())
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=77),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=77),
        )
        context = SimpleNamespace(
            args=["My", "withdrawal", "is", "pending"],
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "gemini_client": object(),
                }
            ),
        )
        with (
            patch.object(bot, "DB_PATH", db_path),
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Check your receiving limit.", [])),
            ) as ai_answer,
        ):
            asyncio.run(bot.ask_command(update, context))
            history = bot.get_history(77)
        ai_answer.assert_awaited_once()
        self.assertEqual(
            [entry["role"] for entry in history],
            ["user", "assistant"],
        )
        self.assertEqual(history[-1]["content"], "Check your receiving limit.")

    def test_ask_command_uses_configured_gemini_chat_provider(self):
        gemini_client = object()
        message = SimpleNamespace(reply_text=AsyncMock(), reply_photo=AsyncMock())
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=77),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=77),
        )
        context = SimpleNamespace(
            args=["How", "do", "I", "check", "my", "wallet?"],
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "gemini_client": gemini_client,
                }
            ),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "ask-gemini.sqlite3"),
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Open the wallet page.", [])),
            ) as ai_answer,
        ):
            asyncio.run(bot.ask_command(update, context))

        self.assertIs(
            ai_answer.await_args.kwargs["gemini_client"],
            gemini_client,
        )
        message.reply_text.assert_awaited_once()

    def test_report_user_text_is_sent_without_telegram_markdown_parsing(self):
        message = SimpleNamespace(
            text="/report 894235 *_[unexpected]_—",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=77, username="user_name", first_name="User"),
        )
        with patch.object(bot, "DB_PATH", self.root / "report.sqlite3"):
            asyncio.run(bot.report_command(update, SimpleNamespace()))
        message.reply_text.assert_awaited_once()
        sent_text = message.reply_text.await_args.args[0]
        self.assertIn("*_[unexpected]_—", sent_text)
        self.assertNotIn("parse_mode", message.reply_text.await_args.kwargs)

    def test_sensitive_message_without_ipay_question_is_ignored(self):
        message = SimpleNamespace(
            text="My OTP is 123456",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=43),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "last_message_at": {},
                }
            )
        )
        with (
            patch.object(bot, "_ai_answer", new=AsyncMock()) as ai_answer,
            patch.object(bot, "add_message") as add_message,
        ):
            asyncio.run(bot.ai_reply(update, context))
        ai_answer.assert_not_awaited()
        add_message.assert_not_called()
        message.reply_text.assert_not_awaited()

    def test_group_messages_only_trigger_when_mentioning_or_replying_to_bot(self):
        bot_user = SimpleNamespace(id=777, username="ipaybot")
        mention = SimpleNamespace(type="mention", extract=lambda text: "@ipaybot")
        mentioned_message = SimpleNamespace(
            text="@ipaybot where is my deposit?",
            entities=[mention],
        )
        unrelated_message = SimpleNamespace(
            text="@someone where is my deposit?",
            entities=[SimpleNamespace(type="mention", extract=lambda text: "@someone")],
        )
        reply_message = SimpleNamespace(
            text="My withdrawal is delayed",
            reply_to_message=SimpleNamespace(
                from_user=SimpleNamespace(id=777),
            ),
        )

        self.assertTrue(bot._is_group_message_for_bot(mentioned_message, bot_user))
        self.assertFalse(bot._is_group_message_for_bot(unrelated_message, bot_user))
        self.assertTrue(bot._is_group_message_for_bot(reply_message, bot_user))
        self.assertTrue(
            bot._is_group_message_for_bot(
                SimpleNamespace(
                    text="Please help with my order",
                    entities=[
                        SimpleNamespace(
                            type="text_mention",
                            user=SimpleNamespace(id=777),
                        )
                    ],
                ),
                bot_user,
            )
        )

    def test_ai_reply_requires_an_ipay_mention_and_a_question(self):
        self.assertTrue(bot._is_ipay_question("iPAY, how do I check my balance"))
        self.assertTrue(bot._is_ipay_question("@ipaybot where can I get support"))
        self.assertFalse(bot._is_ipay_question("How do I check my balance?"))
        self.assertFalse(bot._is_ipay_question("iPAY support"))
        self.assertFalse(bot._is_ipay_question("my ipayment is working?"))

        for text in ("How do I check my balance?", "iPAY support"):
            with self.subTest(text=text):
                message = SimpleNamespace(
                    text=text,
                    message_id=490,
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_message=message,
                    effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=490),
                )
                context = SimpleNamespace(
                    application=SimpleNamespace(bot_data={})
                )
                with patch.object(bot, "_ai_answer", new=AsyncMock()) as ai_answer:
                    asyncio.run(bot.ai_reply(update, context))

                ai_answer.assert_not_awaited()
                message.reply_text.assert_not_awaited()

    def test_mentioned_group_question_gets_an_isolated_reply(self):
        message = SimpleNamespace(
            text="@ipaybot where is my deposit?",
            entities=[
                SimpleNamespace(type="mention", extract=lambda text: "@ipaybot")
            ],
            message_id=501,
            reply_text=AsyncMock(),
        )
        user = SimpleNamespace(id=123)
        update = SimpleNamespace(
            effective_message=message,
            effective_user=user,
            effective_chat=SimpleNamespace(type=bot.ChatType.SUPERGROUP, id=-10042),
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(id=777, username="ipaybot"),
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "last_message_at": {},
                }
            ),
        )
        conversation_id = bot._group_conversation_id(-10042, 123, 501)
        with (
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Check the payment status.", [])),
            ) as ai_answer,
            patch.object(
                bot,
                "_async_get_settings",
                new=AsyncMock(
                    return_value={"ai_enabled": "on", "enabled_languages": ""}
                ),
            ),
            patch.object(
                bot,
                "_async_add_conversation_turn",
                new=AsyncMock(),
            ) as add_turn,
        ):
            asyncio.run(bot.ai_reply(update, context))

        ai_answer.assert_awaited_once()
        self.assertEqual(ai_answer.await_args.args[1], conversation_id)
        self.assertNotEqual(conversation_id, -10042)
        add_turn.assert_awaited_once_with(
            conversation_id,
            "@ipaybot where is my deposit?",
            "Check the payment status.",
        )
        self.assertIn("Check the payment status.", message.reply_text.await_args.args[0])

    def test_group_reply_to_bot_message_gets_a_response(self):
        message = SimpleNamespace(
            text="iPAY, I tried that, what next?",
            message_id=504,
            reply_to_message=SimpleNamespace(
                text="Relink your wallet in the iPAY app.",
                from_user=SimpleNamespace(id=777, is_bot=True),
            ),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=123),
            effective_chat=SimpleNamespace(type=bot.ChatType.GROUP, id=-10043),
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(id=777, username="ipaybot"),
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide(), "last_message_at": {}}
            ),
        )
        with (
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Check whether the wallet is now linked.", [])),
            ) as ai_answer,
            patch.object(bot, "add_message"),
        ):
            asyncio.run(bot.ai_reply(update, context))

        ai_answer.assert_awaited_once()
        self.assertIn(
            "Relink your wallet",
            ai_answer.await_args.args[0],
        )
        self.assertIn(
            "iPAY, I tried that, what next?",
            ai_answer.await_args.args[0],
        )
        message.reply_text.assert_awaited_once()

    def test_duplicate_ai_update_is_processed_once_concurrently(self):
        message = SimpleNamespace(
            text="How do I check a pending iPAY payment?",
            message_id=505,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            update_id=9005,
            effective_message=message,
            effective_user=SimpleNamespace(id=123),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=123),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide(), "last_message_at": {}}
            )
        )
        with (
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Check the payment app status.", [])),
            ) as ai_answer,
            patch.object(
                bot,
                "_async_get_settings",
                new=AsyncMock(
                    return_value={"ai_enabled": "on", "enabled_languages": ""}
                ),
            ),
            patch.object(
                bot,
                "_async_add_conversation_turn",
                new=AsyncMock(
                    side_effect=RuntimeError("storage unavailable")
                ),
            ) as save_turn,
            patch.object(bot, "_save_question_event", new=AsyncMock()),
            patch.object(bot, "_matching_custom_faqs", return_value=[]),
        ):
            async def process_duplicate_update():
                await asyncio.gather(
                    bot.ai_reply(update, context),
                    bot.ai_reply(update, context),
                )

            with self.assertLogs("ipay-bot", level="WARNING") as logs:
                asyncio.run(process_duplicate_update())

        ai_answer.assert_awaited_once()
        message.reply_text.assert_awaited_once()
        save_turn.assert_awaited_once()
        self.assertIn("Conversation history persistence failed", logs.output[0])

    def test_unaddressed_group_question_is_ignored_before_retrieval(self):
        for index, text in enumerate(
            (
                "My deposit is delayed",
                "good morning everyone",
                "Anyone watched that movie?",
            )
        ):
            with self.subTest(text=text):
                message = SimpleNamespace(
                    text=text,
                    message_id=502 + index,
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_message=message,
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(type=bot.ChatType.GROUP, id=-42),
                )
                guide = MagicMock()
                context = SimpleNamespace(
                    bot=SimpleNamespace(id=777, username="ipaybot"),
                    application=SimpleNamespace(bot_data={"guide": guide}),
                )
                with patch.object(bot, "_ai_answer", new=AsyncMock()) as ai_answer:
                    asyncio.run(bot.ai_reply(update, context))
                ai_answer.assert_not_awaited()
                guide.retrieve.assert_not_called()
                message.reply_text.assert_not_awaited()

    def test_greetings_reply_in_private_and_when_addressed_in_groups(self):
        cases = (
            ("hi", bot.ChatType.PRIVATE, False, True),
            ("helo", bot.ChatType.PRIVATE, False, True),
            ("@ipaybot hii", bot.ChatType.SUPERGROUP, True, True),
            ("@ipaybot hello!!!", bot.ChatType.GROUP, True, True),
            ("hello everyone", bot.ChatType.SUPERGROUP, False, False),
        )
        for index, (text, chat_type, addressed, should_reply) in enumerate(cases):
            with self.subTest(text=text, chat_type=chat_type):
                message = SimpleNamespace(
                    text=text,
                    message_id=600 + index,
                    entities=(
                        [SimpleNamespace(type="mention", extract=lambda value: "@ipaybot")]
                        if addressed
                        else []
                    ),
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_message=message,
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(
                        type=chat_type,
                        id=-10042 - index,
                    ),
                )
                context = SimpleNamespace(
                    bot=SimpleNamespace(id=777, username="ipaybot"),
                    application=SimpleNamespace(bot_data={}),
                )

                asyncio.run(bot.ai_reply(update, context))

                if should_reply:
                    message.reply_text.assert_awaited_once_with(bot.HI_RESPONSE)
                else:
                    message.reply_text.assert_not_awaited()

    def test_greeting_command_aliases_are_registered(self):
        application = bot.build_application(
            "FAKE:TOKEN",
            guide=self.make_guide(),
        )
        registered_commands = {
            command
            for handlers in application.handlers.values()
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertTrue(
            {"hi", "hii", "hello", "helo", "hey", "hiya"}.issubset(
                registered_commands
            )
        )

    def test_automatic_greeting_deduplicates_with_hi_command(self):
        message = SimpleNamespace(text="hi", message_id=650, reply_text=AsyncMock())
        chat = SimpleNamespace(id=-10042, type=bot.ChatType.SUPERGROUP)
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=123),
            effective_chat=chat,
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))

        asyncio.run(bot.hi_command(update, context))
        asyncio.run(bot.ai_reply(update, context))

        message.reply_text.assert_awaited_once_with(bot.HI_RESPONSE)

    def test_greeting_words_inside_sentences_use_normal_support_handler(self):
        messages = (
            "iPAY, I need help with withdrawal?",
            "How can I say hello to someone in iPAY?",
        )
        for index, text in enumerate(messages):
            with self.subTest(text=text):
                message = SimpleNamespace(
                    text=text,
                    message_id=700 + index,
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_message=message,
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(
                        type=bot.ChatType.PRIVATE,
                        id=700 + index,
                    ),
                )
                context = SimpleNamespace(
                    application=SimpleNamespace(
                        bot_data={
                            "guide": self.make_guide(),
                            "last_message_at": {},
                        }
                    )
                )
                answer = "Here is the relevant support guidance."
                with (
                    patch.object(bot, "DB_PATH", self.root / f"greeting-{index}.sqlite3"),
                    patch.object(
                        bot,
                        "_async_get_settings",
                        new=AsyncMock(
                            return_value={
                                "ai_enabled": "on",
                                "enabled_languages": "English",
                            }
                        ),
                    ),
                    patch.object(
                        bot,
                        "_ai_answer",
                        new=AsyncMock(return_value=(answer, [])),
                    ) as ai_answer,
                    patch.object(bot, "_async_add_conversation_turn", new=AsyncMock()),
                    patch.object(bot, "_save_question_event", new=AsyncMock()),
                ):
                    asyncio.run(bot.ai_reply(update, context))

                ai_answer.assert_awaited_once()
                self.assertEqual(ai_answer.await_args.args[0], text)
                self.assertIn(answer, message.reply_text.await_args.args[0])
                self.assertNotEqual(message.reply_text.await_args.args[0], bot.HI_RESPONSE)

    def test_group_greeting_gets_reply_only_when_addressed_to_bot(self):
        cases = (
            (
                "@ipaybot hi",
                None,
                [SimpleNamespace(type="mention", extract=lambda text: "@ipaybot")],
                True,
            ),
            (
                "hello",
                SimpleNamespace(from_user=SimpleNamespace(id=777)),
                [],
                True,
            ),
            ("hi", None, [], False),
        )
        for index, (text, reply_to_message, entities, should_reply) in enumerate(cases):
            with self.subTest(text=text, should_reply=should_reply):
                message = SimpleNamespace(
                    text=text,
                    reply_to_message=reply_to_message,
                    entities=entities,
                    message_id=503 + index,
                    reply_text=AsyncMock(),
                    reply_photo=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_message=message,
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(
                        type=bot.ChatType.SUPERGROUP,
                        id=-10042,
                    ),
                )
                context = SimpleNamespace(
                    bot=SimpleNamespace(id=777, username="ipaybot"),
                    application=SimpleNamespace(
                        bot_data={"guide": self.make_guide(), "last_message_at": {}}
                    ),
                )
                with patch.object(
                    bot,
                    "_send_home_message",
                    new=AsyncMock(),
                ) as home_message:
                    asyncio.run(bot.ai_reply(update, context))

                if should_reply:
                    message.reply_text.assert_awaited_once_with(bot.HI_RESPONSE)
                else:
                    message.reply_text.assert_not_awaited()
                message.reply_photo.assert_not_awaited()
                home_message.assert_not_awaited()

    def test_relevant_page_image_is_sent_with_a_caption(self):
        image_path = self.root / "page.jpg"
        image_path.write_bytes(b"test image")
        message = SimpleNamespace(reply_photo=AsyncMock())
        page = SimpleNamespace(page_number=3, image_path=image_path)
        sent = asyncio.run(bot._send_guide_page(message, page))
        self.assertTrue(sent)
        message.reply_photo.assert_awaited_once()
        self.assertIn("page 3", message.reply_photo.await_args.kwargs["caption"])

    def test_missing_telegram_token_fails_explicitly(self):
        with patch.object(bot, "TELEGRAM_BOT_TOKEN", ""):
            with self.assertRaisesRegex(RuntimeError, "Missing TELEGRAM_BOT_TOKEN"):
                bot.main()

    def test_missing_start_url_does_not_invent_destination(self):
        with patch.object(bot, "START_URL", ""):
            keyboard = bot.start_keyboard()
        buttons = [
            button
            for row in keyboard.inline_keyboard
            for button in row
        ]
        self.assertFalse(any(button.url for button in buttons))
        self.assertIn(
            "nav:menu",
            {button.callback_data for button in buttons},
        )

    def test_withdrawal_image_and_explanation_replace_current_menu(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "withdrawal_delay.jpg").write_bytes(b"test image")
        query = SimpleNamespace(
            data="issue:withdrawal",
            message=SimpleNamespace(
                photo=[object()],
                reply_text=AsyncMock(),
                reply_photo=AsyncMock(),
            ),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images):
            asyncio.run(bot.handle_callback(SimpleNamespace(callback_query=query), context))
        query.edit_message_media.assert_not_awaited()
        query.message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()
        caption = query.message.reply_photo.await_args.kwargs["caption"]
        self.assertEqual(caption, bot._issue_answer("withdrawal")[0])
        self.assertIn("Check your daily UPI receiving limit.", caption)
        self.assertIn("Try relinking your wallet if needed.", caption)
        self.assertIn("Wait for the status update.", caption)
        self.assertIn("Contact iPay support if the delay continues.", caption)
        self.assertNotIn("guide", caption.lower())
        self.assertNotIn("Owner-provided", caption)

    def test_issue_image_replaces_home_image_without_posting_second_photo(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "withdrawal_delay.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:withdrawal",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(
            bot,
            "DEPOSIT_IMAGE_PATH",
            custom_images / "deposit_problem.jpg",
        ):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["photo"].filename,
            "withdrawal_delay.jpg",
        )

    def test_issue_image_replaces_current_message_without_editing(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "deposit_problem.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:deposit",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )

        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        message.reply_text.assert_not_awaited()
        query.edit_message_caption.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["photo"].filename,
            "deposit_problem.jpg",
        )
        self.assertIn(
            "◆ iPAY – DEPOSIT ISSUE",
            message.reply_photo.await_args.kwargs["caption"],
        )

    def test_stale_cached_image_id_retries_upload_with_local_file(self):
        image_path = self.root / "deposit_problem.jpg"
        image_path.write_bytes(b"test image")
        bot.PHOTO_FILE_IDS[bot._image_cache_key(image_path)] = "stale-file-id"
        message = SimpleNamespace(
            photo=[object()],
            reply_photo=AsyncMock(
                side_effect=[
                    BadRequest("Photo file not found"),
                    SimpleNamespace(photo=[SimpleNamespace(file_id="fresh-file-id")]),
                ]
            ),
        )
        query = SimpleNamespace(
            message=message,
            delete_message=AsyncMock(),
        )
        result = asyncio.run(
            bot._replace_callback_image(
                SimpleNamespace(callback_query=query),
                image_path,
                "Deposit help",
                bot.issues_keyboard(),
            )
        )
        self.assertTrue(result)
        self.assertEqual(message.reply_photo.await_count, 2)
        retried_photo = message.reply_photo.await_args.kwargs["photo"]
        self.assertIsInstance(retried_photo, bot.InputFile)
        query.delete_message.assert_awaited_once()
        self.assertEqual(
            bot.PHOTO_FILE_IDS[bot._image_cache_key(image_path)],
            "fresh-file-id",
        )

    def test_back_from_issue_details_returns_to_issue_menu(self):
        image_dir = Path(__file__).resolve().parents[1] / "custom_images"
        message = SimpleNamespace(
            photo=[object()],
            chat=SimpleNamespace(id=54),
            message_id=900,
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="menu:issues",
            message=message,
            from_user=SimpleNamespace(id=54),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=message.chat,
            effective_user=query.from_user,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide(), "menu_history": {}}
            )
        )
        with (
            patch.object(bot, "ISSUES_IMAGE_PATH", image_dir / "customer_service.png"),
            patch.object(bot, "CUSTOM_IMAGES_DIR", image_dir),
            patch.object(bot, "DEPOSIT_IMAGE_PATH", image_dir / "deposit_problem.jpg"),
        ):
            asyncio.run(bot.handle_callback(update, context))

            query.data = "issue:deposit"
            asyncio.run(bot.handle_callback(update, context))

            query.data = "nav:back"
            asyncio.run(bot.handle_callback(update, context))

        query.edit_message_media.assert_not_awaited()
        self.assertEqual(message.reply_photo.await_count, 3)
        final_menu = message.reply_photo.await_args.kwargs
        self.assertEqual(final_menu["photo"].filename, "customer_service.png")
        self.assertIn(
            "Describe your issue",
            final_menu["caption"],
        )
        self.assertIn("reply_markup", final_menu)
        history_key = (message.chat.id, query.from_user.id)
        self.assertEqual(
            context.application.bot_data["menu_history"][history_key],
            ["nav:menu", "menu:issues"],
        )

    def test_deposit_issue_replaces_menu_image_with_supplied_image(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "deposit_problem.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:deposit",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(
            bot,
            "DEPOSIT_IMAGE_PATH",
            custom_images / "deposit_problem.jpg",
        ):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        self.assertEqual(message.reply_photo.await_count, 1)
        media = message.reply_photo.await_args.kwargs
        self.assertEqual(media["photo"].filename, "deposit_problem.jpg")
        self.assertNotIn("Owner-provided deposit illustration", media["caption"])
        self.assertNotIn("24-hour timing", media["caption"])
        self.assertEqual(media["caption"], bot._issue_answer("deposit")[0])
        self.assertTrue(media["caption"].startswith("◆ iPAY – DEPOSIT ISSUE"))
        self.assertIn("Use your iPay-linked wallet only.", media["caption"])
        self.assertIn("Payment pending? Check the status before paying again.", media["caption"])
        self.assertNotIn("Owner-provided", media["caption"])
        self.assertEqual(message.reply_text.await_count, 0)

    def test_upi_issue_uses_supplied_image(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "upi_locked.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:upi",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        self.assertEqual(
            message.reply_photo.await_args.kwargs["photo"].filename,
            "upi_locked.jpg",
        )
        caption = message.reply_photo.await_args.kwargs["caption"]
        self.assertEqual(
            caption,
            "◆ iPAY – UPI BLOCKED / LOCKED\n\n"
            "🔍 IMPORTANT CHECKS\n"
            "📱 Follow the instructions shown in the above image.\n"
            "🏦 Check for restrictions from your bank or wallet provider.\n\n"
            "⚙️ WHAT TO DO NEXT\n"
            "🚫 Avoid repeated payment attempts while UPI is locked.\n"
            "💸 Make a ₹1 transfer to your own UPI only if instructed by the app.\n"
            "🏦 Contact your bank or wallet provider if UPI is blocked.\n"
            "📞 Contact iPay support if the issue continues.",
        )
        self.assertNotIn("Owner-provided", caption)

    def test_order_locked_issue_uses_requested_guidance(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "order_locked.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:locked",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
        )
        expected_reply = bot.ORDER_IMAGE_REPLIES[3]
        previous_key = "screenshot_reply_choice:-100:7:order"
        bot_data = {
            "guide": self.make_guide(),
            previous_key: bot.ORDER_IMAGE_REPLIES[0],
        }
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data=bot_data)
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=-100),
            effective_user=SimpleNamespace(id=7),
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images), patch.object(
            bot.random,
            "choice",
            return_value=expected_reply,
        ) as choose:
            asyncio.run(
                bot.handle_callback(update, context)
            )
        message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        caption = message.reply_photo.await_args.kwargs["caption"]
        self.assertEqual(caption, expected_reply)
        self.assertNotIn(bot.ORDER_IMAGE_REPLIES[0], choose.call_args.args[0])
        self.assertEqual(bot_data[previous_key], expected_reply)

    def test_commission_issue_uses_image_with_structured_guidance(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "commission.jpg").write_bytes(b"test image")
        message = SimpleNamespace(
            photo=[object()],
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data="issue:commission",
            message=message,
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        media = message.reply_photo.await_args.kwargs
        self.assertEqual(media["photo"].filename, "commission.jpg")
        self.assertTrue(media["caption"].startswith("COMMISSION\n\nKEY POINTS"))
        self.assertIn("Rates and bonuses can vary by offer and completed order.", media["caption"])
        self.assertNotIn("WHAT TO DO NEXT", media["caption"])
        self.assertNotIn("Ask support to confirm the rate", media["caption"])
        self.assertNotIn("guide", media["caption"].lower())
        self.assertNotIn("Owner-provided", media["caption"])
        self.assertEqual(message.reply_photo.await_count, 1)
        self.assertEqual(message.reply_text.await_count, 0)

    def test_rewards_issue_sends_quota_illustration_with_structured_guidance(self):
        custom_images = self.root / "custom_images"
        custom_images.mkdir()
        (custom_images / "reward_quota.jpg").write_bytes(b"test image")
        query = SimpleNamespace(
            data="issue:rewards",
            message=SimpleNamespace(
                photo=[object()],
                reply_text=AsyncMock(),
                reply_photo=AsyncMock(),
            ),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide()}
            )
        )
        with patch.object(bot, "CUSTOM_IMAGES_DIR", custom_images):
            asyncio.run(
                bot.handle_callback(SimpleNamespace(callback_query=query), context)
            )
        query.edit_message_media.assert_not_awaited()
        query.delete_message.assert_awaited_once()
        query.message.reply_photo.assert_awaited_once()
        caption = query.message.reply_photo.await_args.kwargs["caption"]
        self.assertTrue(caption.startswith("MISSING REWARD\n\nCHECK THESE KEY POINTS"))
        self.assertIn("Ask support to clarify any task threshold or calculation.", caption)
        self.assertNotIn("guide", caption.lower())
        self.assertNotIn("Owner-provided", caption)

    def test_wallet_menu_replaces_current_message_without_editing(self):
        query = SimpleNamespace(
            data="menu:wallets",
            message=SimpleNamespace(
                photo=[object()],
                reply_photo=AsyncMock(),
                reply_text=AsyncMock(),
            ),
            answer=AsyncMock(),
            delete_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        with patch.object(
            bot,
            "WALLET_IMAGE_PATH",
            Path(__file__).resolve().parents[1]
            / "custom_images"
            / "supported_wallets.png",
        ):
            asyncio.run(
                bot.handle_callback(
                    SimpleNamespace(callback_query=query),
                    context,
                )
            )
        query.edit_message_media.assert_not_awaited()
        query.message.reply_photo.assert_awaited_once()
        query.delete_message.assert_awaited_once()
        sent_photo = query.message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "supported_wallets.png")
        self.assertEqual(
            sent_photo["caption"],
            (
                "◆ iPAY – SUPPORTED WALLETS\n\n"
                "📈 PAYIN WALLETS\n"
                "▪️ ✅ PhonePe\n"
                "▪️ ✅ Paytm\n"
                "▪️ ✅ MobiKwik\n"
                "▪️ ✅ Freecharge\n\n"
                "💼 BUSINESS WALLETS (Recommended)\n"
                "▪️ Google Pay Business\n"
                "▪️ PhonePe Business\n"
                "▪️ Paytm Business\n\n"
                "⚠️ Business wallets are recommended for smoother collections."
            ),
        )
        self.assertEqual(
            [
                button.callback_data
                for row in sent_photo["reply_markup"].inline_keyboard
                for button in row
            ],
            ["wallet:payin", "wallet:payout", "nav:back"],
        )

    def test_wallet_command_uses_the_supported_wallet_image(self):
        message = SimpleNamespace(
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        asyncio.run(bot._send_wallets(message))
        message.reply_photo.assert_awaited_once()
        sent_photo = message.reply_photo.await_args.kwargs
        self.assertEqual(sent_photo["photo"].filename, "supported_wallets.png")
        self.assertIn("SUPPORTED WALLETS", sent_photo["caption"])

    def test_payin_and_payout_update_caption_without_replacing_wallet_image(self):
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"guide": self.make_guide()})
        )
        for action, expected_title, expected_wallets in (
            ("wallet:payin", "PAYIN", ("PhonePe", "Paytm", "MobiKwik", "Freecharge")),
            (
                "wallet:payout",
                "PAYOUT",
                ("PhonePe", "Paytm", "MobiKwik", "Freecharge"),
            ),
        ):
            with self.subTest(action=action), patch.object(
                bot,
                "WALLET_IMAGE_PATH",
                Path(__file__).resolve().parents[1]
                / "custom_images"
                / "supported_wallets.png",
            ):
                message = SimpleNamespace(
                    photo=[object()],
                    reply_photo=AsyncMock(),
                    reply_text=AsyncMock(),
                )
                query = SimpleNamespace(
                    data=action,
                    message=message,
                    answer=AsyncMock(),
                    delete_message=AsyncMock(),
                    edit_message_media=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_caption=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                asyncio.run(
                    bot.handle_callback(
                        SimpleNamespace(callback_query=query),
                        context,
                    )
                )
                query.edit_message_media.assert_not_awaited()
                query.message.reply_photo.assert_awaited_once()
                query.delete_message.assert_awaited_once()
                media = query.message.reply_photo.await_args.kwargs
                self.assertEqual(media["photo"].filename, "supported_wallets.png")
                self.assertIn(expected_title, media["caption"])
                for wallet in expected_wallets:
                    self.assertIn(wallet, media["caption"])
                if action == "wallet:payout":
                    self.assertNotIn("Google Pay", media["caption"])
                    self.assertNotIn("Business", media["caption"])
                    self.assertEqual(
                        media["caption"],
                        (
                            "◆ iPAY – SUPPORTED WALLETS\n\n"
                            "💸 PAYOUT WALLETS\n"
                            "▪️ PhonePe\n"
                            "▪️ Paytm\n"
                            "▪️ MobiKwik\n"
                            "▪️ Freecharge\n\n"
                            "◆ USE SUPPORTED WALLETS FOR SMOOTH PAYOUTS!"
                        ),
                    )
                else:
                    self.assertIn("Google Pay Business", media["caption"])
                    self.assertIn("PhonePe Business", media["caption"])
                    self.assertIn("Paytm Business", media["caption"])
                    self.assertIn(
                        "Business wallets are recommended for smoother collections.",
                        media["caption"],
                    )
                self.assertIn(
                    "nav:back",
                    [
                        button.callback_data
                        for row in media["reply_markup"].inline_keyboard
                        for button in row
                    ],
                )

    def test_boost_classifier_matches_curated_requests_and_ignores_chatter(self):
        examples = (
            ("ID-642273\nBoost sale Boss\n@Ipay811\n@Ipay800", bot.BOOST_SALE),
            ("ID 642273\nBoost Sale", bot.BOOST_SALE),
            ("UID: 642273\nBoost please", bot.BOOST_HELP_REQUEST),
            ("642273\nBoost applied request", bot.BOOST_REQUEST),
            ("ID-642273\nBoost sell boss\n@Ipay811", bot.BOOST_SALE),
            ("642273\nNeed boost support", bot.BOOST_HELP_REQUEST),
            ("Boss boost this user\nUID 642273", bot.BOOST_REQUEST),
            ("Boost required\nID: 642273", bot.BOOST_REQUEST),
            ("bost sale", bot.BOOST_SALE),
            ("bo ost sale", bot.BOOST_SALE),
            ("bo0st sale", bot.BOOST_SALE),
            ("b00st sale", bot.BOOST_SALE),
            ("boost sael", bot.BOOST_SALE),
            ("boostt sale", bot.BOOST_SALE),
            ("BOOST PLEASE", bot.BOOST_HELP_REQUEST),
            ("boost plz", bot.BOOST_HELP_REQUEST),
            ("boost details UID 642273", bot.BOOST_DETAILS),
            ("boost applied", bot.BOOST_STATUS_QUERY),
            ("boost completed", bot.BOOST_STATUS_QUERY),
        )
        false_positives = []
        false_negatives = []
        for text, expected_category in examples:
            result = bot.classify_boost_message(text)
            if result is None:
                false_negatives.append(text)
            elif result.category != expected_category:
                self.fail(f"{text!r} classified as {result.category}, expected {expected_category}")
            self.assertNotIn(
                result.category if result else None,
                {bot.BOOST_APPLIED, bot.BOOST_COMPLETED},
            )

        ordinary_messages = (
            "How does boost work?",
            "What does boost mean to the sales team?",
            "I think this app boost is interesting",
            "The boost sale was announced yesterday",
        )
        for text in ordinary_messages:
            if bot.classify_boost_message(text) is not None:
                false_positives.append(text)

        self.assertEqual(false_positives, [])
        self.assertEqual(false_negatives, [])

    def test_boost_classifier_extracts_uid_and_usernames_safely(self):
        result = bot.classify_boost_message(
            "ID-642273\nBoost sale Boss\n@Ipay811\n@Ipay800\n@IPAY800"
        )
        self.assertEqual(result.uid, "642273")
        self.assertEqual(
            result.usernames,
            ("@Ipay811", "@Ipay800", "@IPAY800"),
        )

        self.assertEqual(
            bot.classify_boost_message("UID: 642273 boost sale").uid,
            "642273",
        )
        self.assertEqual(
            bot.classify_boost_message("ID 642273 boost sale").uid,
            "642273",
        )

        invalid = bot.classify_boost_message("ID 12345 boost sale")
        self.assertEqual(invalid.category, bot.BOOST_INVALID_UID)
        self.assertEqual(invalid.uid_issue, "invalid")

        ambiguous = bot.classify_boost_message("boost sale 642273 123456")
        self.assertEqual(ambiguous.category, bot.BOOST_INVALID_UID)
        self.assertEqual(ambiguous.uid_issue, "ambiguous")

        labeled = bot.classify_boost_message("ID 642273 order 123456 boost sale")
        self.assertEqual(labeled.uid, "642273")

        username_only = bot.classify_boost_message("boost sale @Ipay811")
        self.assertIsNone(username_only.uid)
        self.assertEqual(username_only.uid_issue, "missing")
        self.assertEqual(username_only.usernames, ("@Ipay811",))

    def test_boost_message_claim_is_atomic_and_persistent(self):
        db_path = self.root / "boost-message-claims.sqlite3"
        with patch.object(bot, "DB_PATH", db_path):
            self.assertTrue(bot._claim_boost_message(-100, 500))
            schema_key = str(db_path.resolve())
            bot._DB_INITIALIZED_PATHS.discard(schema_key)
            self.assertFalse(bot._claim_boost_message(-100, 500))

            with ThreadPoolExecutor(max_workers=8) as executor:
                claims = list(
                    executor.map(
                        lambda _: bot._claim_boost_message(-100, 501),
                        range(16),
                    )
                )
            self.assertEqual(sum(claims), 1)
            self.assertTrue(bot._claim_boost_message(-101, 501))
            self.assertTrue(bot._claim_boost_message(-100, 502))

    def test_automatic_boost_replies_keep_mentions_and_never_confirm_completion(self):
        async def scenario():
            db_path = self.root / "automatic-boost.sqlite3"
            message = SimpleNamespace(
                text="@ipaybot iPAY, can I request this boost?\n"
                "ID-642273\nBoost sale Boss\n@Ipay811\n@Ipay800",
                message_id=501,
                chat_id=-100123,
                reply_text=AsyncMock(),
            )
            chat = SimpleNamespace(id=-100123, type="supergroup")
            user = SimpleNamespace(id=77, username="seller", first_name="Seller")
            update = SimpleNamespace(
                effective_message=message,
                effective_chat=chat,
                effective_user=user,
            )
            context = SimpleNamespace(
                bot=SimpleNamespace(username="ipaybot"),
                application=SimpleNamespace(bot_data={"guide": MagicMock()}),
                args=[],
            )
            with (
                patch.object(bot, "DB_PATH", db_path),
                patch.object(bot, "record_boost_request") as record_request,
                patch.object(bot, "reserve_boost_request") as reserve_request,
                patch.object(bot, "save_user_uid") as save_uid,
                patch.object(bot, "_save_question_event", new=AsyncMock()),
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]),
            ):
                await bot.ai_reply(update, context)

            response = message.reply_text.await_args.args[0]
            self.assertEqual(message.reply_text.await_count, 1)
            self.assertIn("642273", response)
            self.assertIn("@Ipay811", response)
            self.assertIn("@Ipay800", response)
            self.assertIn("Boost sale", response)
            self.assertNotIn("applied successfully", response.lower())
            record_request.assert_called_once()
            reserve_request.assert_not_called()
            save_uid.assert_not_called()

            status_message = SimpleNamespace(
                text="@ipaybot iPAY, was the boost applied?",
                message_id=502,
                chat_id=-100123,
                reply_text=AsyncMock(),
            )
            status_update = SimpleNamespace(
                effective_message=status_message,
                effective_chat=chat,
                effective_user=user,
            )
            with (
                patch.object(bot, "DB_PATH", db_path),
                patch.object(bot, "record_unanswered_question"),
            ):
                await bot.ai_reply(status_update, context)
            status_response = status_message.reply_text.await_args.args[0]
            self.assertIn("can't verify", status_response.lower())
            self.assertNotIn("boost was applied successfully", status_response.lower())

        asyncio.run(scenario())

    def test_simultaneous_boost_messages_are_each_processed_but_duplicates_are_not(self):
        async def scenario():
            db_path = self.root / "concurrent-boost.sqlite3"
            chat = SimpleNamespace(id=900, type="group")
            user = SimpleNamespace(id=901, username="member", first_name="Member")
            messages = [
                SimpleNamespace(
                    text=f"@ipaybot iPAY, can I get boost UID 64227{index}?",
                    message_id=600 + index,
                    chat_id=900,
                    reply_text=AsyncMock(),
                )
                for index in (3, 4)
            ]
            context = SimpleNamespace(
                bot=SimpleNamespace(username="ipaybot"),
                application=SimpleNamespace(bot_data={"guide": MagicMock()}),
                args=[],
            )
            with (
                patch.object(bot, "DB_PATH", db_path),
                patch.object(bot, "record_boost_request") as record_request,
                patch.object(bot, "_save_question_event", new=AsyncMock()),
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]),
            ):
                updates = [
                    SimpleNamespace(
                        effective_message=message,
                        effective_chat=chat,
                        effective_user=user,
                    )
                    for message in messages
                ]
                await asyncio.gather(
                    *(bot.ai_reply(update, context) for update in updates)
                )
                self.assertEqual(record_request.call_count, 2)
                for message in messages:
                    message.reply_text.assert_awaited_once()

                duplicate = messages[0]
                duplicate_update = updates[0]
                await asyncio.gather(
                    bot.ai_reply(duplicate_update, context),
                    bot.ai_reply(duplicate_update, context),
                )
                self.assertEqual(record_request.call_count, 2)
                duplicate.reply_text.assert_awaited_once()

        asyncio.run(scenario())

    def test_boost_command_requires_six_digit_uid(self):
        message = SimpleNamespace(text="/boost 79098", reply_text=AsyncMock())
        update = SimpleNamespace(effective_message=message)
        context = SimpleNamespace(args=["79098"])
        asyncio.run(bot.boost_command(update, context))
        message.reply_text.assert_awaited_once_with(
            bot.BOOST_UID_PROMPT,
            parse_mode="HTML",
        )
        self.assertIn("six-digit iPAY UID", message.reply_text.await_args.args[0])
        self.assertNotIn("invalid", message.reply_text.await_args.args[0].lower())
        self.assertIn("<code>/boost</code>", bot.BOOST_UID_PROMPT)
        self.assertIn("<code>/boost 123456</code>", bot.BOOST_UID_PROMPT)

    def test_boost_command_limits_each_user_to_one_request_per_five_minutes(self):
        db_path = self.root / "boost-cooldowns.sqlite3"
        message = SimpleNamespace(text="/boost 749488", reply_text=AsyncMock())
        user = SimpleNamespace(id=333, username="test_user", first_name="Test")
        update = SimpleNamespace(effective_message=message, effective_user=user)
        context = SimpleNamespace(args=["749488"], user_data={})
        with patch.object(bot, "DB_PATH", db_path), \
                patch.object(bot.time, "time", side_effect=[1000, 1100]), \
                patch.object(bot, "save_user_uid"), \
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]):
            asyncio.run(bot.boost_command(update, context))
            asyncio.run(bot.boost_command(update, context))
        responses = [call.args[0] for call in message.reply_text.await_args_list]
        self.assertEqual(len(responses), 2)
        self.assertIn("Your UID was received", responses[0])
        self.assertIn("Please wait 3m 20s", responses[1])
        with patch.object(bot, "DB_PATH", db_path):
            conn = bot.db()
            try:
                requests = conn.execute(
                    "SELECT outcome, remaining_seconds FROM boost_requests "
                    "WHERE user_id=? ORDER BY requested_at",
                    (333,),
                ).fetchall()
            finally:
                conn.close()
        self.assertEqual(requests, [("received", 0), ("rate_limited", 200)])

    def test_boost_caption_routes_uid_and_request_text(self):
        db_path = self.root / "boost-caption.sqlite3"
        message = SimpleNamespace(
            caption="218532 boost my withdrawal",
            reply_text=AsyncMock(),
        )
        user = SimpleNamespace(id=444, username="trader", first_name="Trader")
        update = SimpleNamespace(effective_message=message, effective_user=user)
        context = SimpleNamespace(args=[], user_data={})
        with patch.object(bot, "DB_PATH", db_path), \
                patch.object(bot, "save_user_uid"), \
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]):
            asyncio.run(bot.boost_caption_handler(update, context))
        message.reply_text.assert_awaited_once()
        response = message.reply_text.await_args.args[0]
        self.assertIn("UID:</b> 218532", response)
        self.assertIn("WITHDRAWAL SUPPORT DETAILS", response)
        with patch.object(bot, "DB_PATH", db_path):
            conn = bot.db()
            try:
                request = conn.execute(
                    "SELECT uid, source, outcome FROM boost_requests WHERE user_id=?",
                    (444,),
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(request, ("218532", "caption", "received"))

    def test_boost_command_has_no_inline_buttons(self):
        message = SimpleNamespace(text="/boost 749488", reply_text=AsyncMock())
        user = SimpleNamespace(id=333, username="test_user", first_name="Test")
        update = SimpleNamespace(effective_message=message, effective_user=user)
        context = SimpleNamespace(args=["749488"])
        with patch.object(bot, "save_user_uid") as save_user_uid, \
                patch.object(bot, "reserve_boost_request", return_value=0), \
                patch.object(bot, "record_boost_request"), \
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]):
            asyncio.run(bot.boost_command(update, context))
        save_user_uid.assert_called_once_with(333, "test_user", "Test", "749488")
        response = message.reply_text.await_args.args[0]
        self.assertIn("WITHDRAWAL SUPPORT DETAILS", response)
        self.assertIn("User:</b> @test_user", response)
        self.assertIn("UID:</b> 749488", response)
        self.assertIn("Your UID was received for the withdrawal boost", response)
        self.assertNotIn("cannot activate a withdrawal boost", response)
        self.assertNotIn("Contact support:", response)
        self.assertNotIn("Priority Support Activated", response)
        self.assertTrue(response.endswith("◆ iPAY – MOVE WITH PURPOSE!"))
        self.assertNotIn("reply_markup", message.reply_text.await_args.kwargs)

    def test_uid_and_notice_commands_tag_user_and_show_notice(self):
        db_path = self.root / "test.db"
        with patch.object(bot, "DB_PATH", str(db_path)):
            message = SimpleNamespace(reply_text=AsyncMock(), text="/uid 894235")
            user = SimpleNamespace(id=5555, username="rajesh", first_name="Rajesh")
            update = SimpleNamespace(effective_message=message, effective_user=user)
            context = SimpleNamespace(args=["894235"])
            asyncio.run(bot.uid_command(update, context))
            message.reply_text.assert_awaited_once()
            sent_text = message.reply_text.await_args.args[0]
            self.assertIn("@rajesh", sent_text)
            self.assertIn("894235", sent_text)
            self.assertIn("USER SUPPORT NOTICE", sent_text)
            self.assertIn("cannot verify", sent_text)

            # Check lookup via tag command
            tag_message = SimpleNamespace(reply_text=AsyncMock(), text="/tag 894235")
            tag_caller = SimpleNamespace(id=9999, username="admin", first_name="Admin")
            tag_update = SimpleNamespace(effective_message=tag_message, effective_user=tag_caller)
            tag_context = SimpleNamespace(args=["894235"])
            asyncio.run(bot.tag_command(tag_update, tag_context))
            tag_message.reply_text.assert_awaited_once()
            tag_text = tag_message.reply_text.await_args.args[0]
            self.assertIn("@rajesh", tag_text)
            self.assertIn("894235", tag_text)

            # Check notice command
            notice_message = SimpleNamespace(reply_text=AsyncMock(), text="/notice 894235")
            notice_update = SimpleNamespace(effective_message=notice_message, effective_user=tag_caller)
            notice_context = SimpleNamespace(args=["894235"])
            asyncio.run(bot.notice_command(notice_update, notice_context))
            notice_message.reply_text.assert_awaited_once()
            notice_text = notice_message.reply_text.await_args.args[0]
            self.assertIn("@rajesh", notice_text)
            self.assertIn("894235", notice_text)
            self.assertIn("USER SUPPORT NOTICE", notice_text)

    def test_boost_command_uses_acknowledgment_without_support_footer(self):
        message = SimpleNamespace(text="/boost 749488", reply_text=AsyncMock())
        user = SimpleNamespace(id=333, username="test_user", first_name="Test")
        update = SimpleNamespace(effective_message=message, effective_user=user)
        context = SimpleNamespace(args=["749488"])
        with patch.object(bot, "save_user_uid"), \
                patch.object(bot, "reserve_boost_request", return_value=0), \
                patch.object(bot, "record_boost_request"), \
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]):
            asyncio.run(bot.boost_command(update, context))
        response = message.reply_text.await_args.args[0]
        self.assertIn("WITHDRAWAL SUPPORT DETAILS", response)
        self.assertIn("Your UID was received for the withdrawal boost", response)
        self.assertNotIn("Contact support:", response)
        self.assertNotIn("cannot activate a withdrawal boost", response)
        self.assertNotIn("ACTIVATED SUCCESSFULLY", response)
        self.assertNotIn("Priority Support Activated", response)

    def test_boost_reply_style_is_selected_randomly_for_each_request(self):
        context = SimpleNamespace(args=["749488"], user_data={})
        user = SimpleNamespace(id=333, username="test_user", first_name="Test")
        acknowledgments = []
        captions = []
        selections = iter(range(7))

        def choose_style(styles):
            return styles[next(selections)]

        with patch.object(bot, "reserve_boost_request", return_value=0), \
                patch.object(bot, "record_boost_request"), \
                patch.object(bot, "save_user_uid"), \
                patch.object(bot.random, "choice", side_effect=choose_style) as choose:
            for _ in range(7):
                message = SimpleNamespace(text="/boost 749488", reply_text=AsyncMock())
                update = SimpleNamespace(effective_message=message, effective_user=user)
                asyncio.run(bot.boost_command(update, context))
                response = message.reply_text.await_args.args[0]
                self.assertNotIn("cannot activate a withdrawal boost", response)
                self.assertNotIn("Contact support:", response)
                self.assertNotIn("Priority Support Activated", response)
                self.assertNotIn("ACTIVATED SUCCESSFULLY", response)
                acknowledgments.append(
                    next(line for line in response.splitlines() if "withdrawal boost" in line.lower())
                )
                captions.append(response.splitlines()[-1])
        self.assertEqual(choose.call_count, 7)
        self.assertEqual(context.user_data, {})
        self.assertEqual(len(set(acknowledgments)), 7)
        self.assertEqual(len(set(captions)), 7)

    def test_ai_reply_triggers_boost_on_typos(self):
        message = SimpleNamespace(
            text="iPAY, can you help with bost 789983?",
            reply_text=AsyncMock(),
            message_id=123,
        )
        chat = SimpleNamespace(id=100, type="private")
        user = SimpleNamespace(id=444, username="trader", first_name="Trader")
        update = SimpleNamespace(effective_message=message, effective_chat=chat, effective_user=user)
        app = SimpleNamespace(bot_data={"guide": MagicMock()})
        context = SimpleNamespace(application=app)
        with patch.object(bot, "DB_PATH", self.root / "boost-auto.sqlite3"), \
                patch.object(bot, "save_user_uid"), \
                patch.object(bot, "reserve_boost_request", return_value=0), \
                patch.object(bot, "record_boost_request"), \
                patch.object(bot, "_save_question_event", new=AsyncMock()), \
                patch.object(bot.random, "choice", side_effect=lambda styles: styles[0]):
            asyncio.run(bot.ai_reply(update, context))
        message.reply_text.assert_awaited_once()
        response = message.reply_text.await_args.args[0]
        self.assertIn("789983", response)
        self.assertIn("WITHDRAWAL SUPPORT DETAILS", response)
        self.assertIn("Your UID was received for the withdrawal boost", response)
        self.assertNotIn("Contact support:", response)

    def test_ai_reply_prompts_for_uid_instead_of_using_general_ai_for_boost(self):
        message = SimpleNamespace(
            text="iPAY, please boost my withdrawal?",
            reply_text=AsyncMock(),
            message_id=124,
        )
        chat = SimpleNamespace(id=100, type="private")
        user = SimpleNamespace(id=445, username="trader", first_name="Trader")
        update = SimpleNamespace(effective_message=message, effective_chat=chat, effective_user=user)
        app = SimpleNamespace(bot_data={"guide": MagicMock()})
        context = SimpleNamespace(application=app)

        with patch.object(bot, "DB_PATH", self.root / "boost-missing-uid.sqlite3"), \
                patch.object(bot, "record_unanswered_question"):
            asyncio.run(bot.ai_reply(update, context))

        message.reply_text.assert_awaited_once_with(
            bot.BOOST_UID_PROMPT,
            parse_mode="HTML",
        )
        self.assertNotIn("cannot", message.reply_text.await_args.args[0].lower())
        self.assertNotIn("contact support", message.reply_text.await_args.args[0].lower())

    def test_new_user_center_buttons_deliver_expected_content(self):
        guide = self.make_guide()
        pdf_path = self.root / "I_PAY_User_Guide.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\ntest pdf")
        how_works = self.root / "how_ipay_works.jpg"
        place_order = self.root / "how_to_place_order.jpg"
        referral = self.root / "referral_rewards.png"
        guidelines = self.root / "smart_guidelines.jpg"
        suggestion = self.root / "security_scammer_reminder.jpg"
        for img in (how_works, place_order, referral, guidelines, suggestion):
            img.write_bytes(b"img")

        context = SimpleNamespace(application=SimpleNamespace(bot_data={"guide": guide}))

        def make_update(action: str):
            msg = SimpleNamespace(
                chat_id=100,
                photo=[],
                reply_text=AsyncMock(),
                reply_photo=AsyncMock(),
                reply_document=AsyncMock(),
            )
            q = SimpleNamespace(
                data=action,
                message=msg,
                answer=AsyncMock(),
                delete_message=AsyncMock(),
            )
            return SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=100), effective_user=SimpleNamespace(id=1)), msg

        with (
            patch.object(bot, "GUIDE_PDF_PATH", pdf_path),
            patch.object(bot, "HOW_IPAY_WORKS_IMAGE_PATH", how_works),
            patch.object(bot, "HOW_TO_PLACE_ORDER_IMAGE_PATH", place_order),
            patch.object(bot, "REFERRAL_IMAGE_PATH", referral),
            patch.object(bot, "GUIDELINES_IMAGE_PATH", guidelines),
            patch.object(bot, "SUGGESTION_IMAGE_PATH", suggestion),
        ):
            update, msg = make_update("menu:new_user")
            asyncio.run(bot.handle_callback(update, context))
            msg.reply_photo.assert_awaited_once()
            self.assertNotIn("caption", msg.reply_photo.await_args.kwargs)
            self.assertIn(
                "newuser:guide",
                [
                    button.callback_data
                    for row in msg.reply_photo.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for button in row
                ],
            )

            update, msg = make_update("newuser:guide")
            asyncio.run(bot.handle_callback(update, context))
            self.assertEqual(msg.reply_document.await_args.kwargs["filename"], "I_PAY_User_Guide.pdf")
            self.assertIn("reply_markup", msg.reply_document.await_args.kwargs)

            for action, expected in (
                ("newuser:how_works", "Register your iPAY account."),
                ("newuser:place_order", "Step 9: Wait for your order confirmation."),
                ("newuser:referral", "Complete 15 orders on the same day."),
                ("newuser:security_alerts", "Never share your OTP, PIN, or password."),
                ("newuser:sales_settings", "Turn OFF sales when not required."),
            ):
                update, msg = make_update(action)
                asyncio.run(bot.handle_callback(update, context))
                msg.reply_photo.assert_awaited_once()
                self.assertIn(expected, msg.reply_photo.await_args.kwargs["caption"])
                self.assertIn("reply_markup", msg.reply_photo.await_args.kwargs)

            update, msg = make_update("newuser:suggestion")
            asyncio.run(bot.handle_callback(update, context))
            msg.reply_photo.assert_awaited_once()
            self.assertIn("SMART SALES SETTINGS", msg.reply_photo.await_args.kwargs["caption"])
            self.assertEqual(msg.reply_photo.await_args.kwargs["parse_mode"], "HTML")
            self.assertIn("reply_markup", msg.reply_photo.await_args.kwargs)

    def test_new_user_menu_fallback_keeps_the_navigation_buttons(self):
        message = SimpleNamespace(
            reply_photo=AsyncMock(),
            reply_text=AsyncMock(),
        )
        query = SimpleNamespace(
            message=message,
            delete_message=AsyncMock(),
        )
        with patch.object(bot, "WELCOME_IMAGE_PATH", self.root / "missing.jpg"):
            asyncio.run(
                bot._show_new_user_menu(SimpleNamespace(callback_query=query))
            )
        self.assertEqual(
            message.reply_text.await_args.args[0],
            "Choose a topic below:",
        )
        self.assertIn("reply_markup", message.reply_text.await_args.kwargs)

    def test_boost_caption_is_not_double_handled_by_ai_reply(self):
        message = SimpleNamespace(text=None, caption="boost 749488", reply_text=AsyncMock(), message_id=555, chat_id=100)
        chat = SimpleNamespace(id=100, type="private")
        user = SimpleNamespace(id=445, username="trader", first_name="Trader")
        update = SimpleNamespace(effective_message=message, effective_chat=chat, effective_user=user)
        app = SimpleNamespace(bot_data={"guide": MagicMock()})
        context = SimpleNamespace(application=app)
        with (
            patch.object(bot, "DB_PATH", self.root / "boost-caption-idempotency.sqlite3"),
            patch.object(bot, "save_user_uid"),
            patch.object(bot, "reserve_boost_request", return_value=0),
            patch.object(bot, "record_boost_request"),
            patch.object(bot, "_save_question_event", new=AsyncMock()),
        ):
            asyncio.run(bot.boost_caption_handler(update, context))
            asyncio.run(bot.ai_reply(update, context))
        message.reply_text.assert_awaited_once()

    def test_resolve_timezone_supports_asia_kolkata(self):
        tz = bot.resolve_timezone("Asia/Kolkata")
        self.assertIsNotNone(tz)

    def test_hi_command_in_private_chat(self):
        message = SimpleNamespace(text="/hi", message_id=1001, reply_text=AsyncMock())
        chat = SimpleNamespace(id=12345, type=bot.ChatType.PRIVATE)
        update = SimpleNamespace(effective_message=message, effective_chat=chat)
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        asyncio.run(bot.hi_command(update, context))
        message.reply_text.assert_awaited_once_with(bot.HI_RESPONSE)

    def test_hi_command_in_group_chat(self):
        message = SimpleNamespace(text="/hi", message_id=1002, reply_text=AsyncMock())
        chat = SimpleNamespace(id=-1009876, type=bot.ChatType.SUPERGROUP)
        update = SimpleNamespace(effective_message=message, effective_chat=chat)
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        asyncio.run(bot.hi_command(update, context))
        message.reply_text.assert_awaited_once_with(bot.HI_RESPONSE)

    def test_hi_command_avoids_duplicate_replies(self):
        message = SimpleNamespace(text="/hi", message_id=2001, reply_text=AsyncMock())
        chat = SimpleNamespace(id=55555, type=bot.ChatType.PRIVATE)
        update = SimpleNamespace(effective_message=message, effective_chat=chat)
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        # First call should reply
        asyncio.run(bot.hi_command(update, context))
        self.assertEqual(message.reply_text.await_count, 1)
        # Duplicate call with identical chat_id and message_id should be ignored
        asyncio.run(bot.hi_command(update, context))
        self.assertEqual(message.reply_text.await_count, 1)
        # Different message_id should be replied to
        new_message = SimpleNamespace(text="/hi", message_id=2002, reply_text=AsyncMock())
        new_update = SimpleNamespace(effective_message=new_message, effective_chat=chat)
        asyncio.run(bot.hi_command(new_update, context))
        self.assertEqual(new_message.reply_text.await_count, 1)

    def test_ordinary_message_containing_hi_does_not_trigger_hi_command(self):
        handler = CommandHandler("hi", bot.hi_command)
        for non_command_text in ("hi", "Hi", "hi there", "say hi", "which bank hi"):
            msg = Message(
                message_id=3001,
                date=datetime.now(timezone.utc),
                chat=Chat(id=100, type="private"),
                text=non_command_text,
            )
            upd = Update(update_id=3001, message=msg)
            # CommandHandler must NOT match ordinary text without leading /
            self.assertFalse(handler.check_update(upd))

    def test_conversation_turn_batches_supabase_storage(self):
        table = MagicMock()
        table.insert.return_value.execute.return_value = SimpleNamespace(data=[])
        table.select.return_value.eq.return_value.order.return_value.order.return_value.range.return_value.execute.return_value = (
            SimpleNamespace(data=[])
        )
        client = MagicMock()
        client.table.return_value = table

        with patch.object(bot, "supabase_enabled", return_value=True), patch.object(
            bot, "supabase_client", return_value=client
        ):
            bot._add_conversation_turn(77, "question", "answer")

        inserted = table.insert.call_args.args[0]
        self.assertEqual([row["role"] for row in inserted], ["user", "assistant"])
        self.assertEqual(
            [row["content"] for row in inserted],
            ["question", "answer"],
        )
        self.assertEqual(table.insert.call_count, 1)
        self.assertEqual(table.select.call_count, 1)
        table.delete.assert_not_called()

    def test_conversation_turn_keeps_only_the_latest_twelve_messages(self):
        db_path = self.root / "conversation-turns.sqlite3"
        with patch.object(bot, "DB_PATH", db_path), patch.object(
            bot, "supabase_enabled", return_value=False
        ):
            for index in range(7):
                bot._add_conversation_turn(
                    77,
                    f"question-{index}",
                    f"answer-{index}",
                )
            history = bot.get_history(77)

        self.assertEqual(len(history), 12)
        self.assertEqual(history[0]["content"], "question-1")
        self.assertEqual(history[-1]["content"], "answer-6")

    def test_async_conversation_turn_uses_worker_and_preserves_write_order(self):
        import threading

        main_thread = threading.get_ident()
        writes = []

        def record(chat_id, question, answer):
            writes.append((chat_id, question, answer, threading.get_ident()))

        with patch.object(bot, "_add_conversation_turn", side_effect=record):
            asyncio.run(bot._async_add_conversation_turn(77, "question", "answer"))

        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][:3], (77, "question", "answer"))
        self.assertNotEqual(writes[0][3], main_thread)

    def test_async_setting_access_runs_sync_database_function_in_worker(self):
        import threading

        main_thread = threading.get_ident()
        observed = []

        def read_setting(key, default=None):
            observed.append((key, default, threading.get_ident()))
            return "on"

        with patch.object(bot, "get_setting", side_effect=read_setting):
            result = asyncio.run(bot._async_get_setting("ai_enabled", "off"))

        self.assertEqual(result, "on")
        self.assertEqual(observed[0][:2], ("ai_enabled", "off"))
        self.assertNotEqual(observed[0][2], main_thread)

    def test_multiple_settings_are_loaded_with_one_supabase_query(self):
        keys = ["ai_enabled", "enabled_languages", "ai_group:-42"]
        rows = [
            {"key": "ai_enabled", "value": "on"},
            {"key": "enabled_languages", "value": "English"},
            {"key": "ai_group:-42", "value": "off"},
        ]
        table = MagicMock()
        table.select.return_value.in_.return_value.execute.return_value = (
            SimpleNamespace(data=rows)
        )
        client = MagicMock()
        client.table.return_value = table

        with patch.object(bot, "supabase_enabled", return_value=True), patch.object(
            bot, "supabase_client", return_value=client
        ):
            settings = bot._get_settings(keys)

        self.assertEqual(settings, {row["key"]: row["value"] for row in rows})
        client.table.assert_called_once_with("settings")
        table.select.assert_called_once_with("key, value")
        table.select.return_value.in_.assert_called_once_with("key", keys)

    def test_multiple_settings_are_loaded_from_sqlite(self):
        db_path = self.root / "batched-settings.sqlite3"
        with patch.object(bot, "DB_PATH", db_path), patch.object(
            bot, "supabase_enabled", return_value=False
        ):
            bot.set_setting("ai_enabled", "off")
            bot.set_setting("enabled_languages", "English")
            settings = bot._get_settings(["ai_enabled", "enabled_languages"])

        self.assertEqual(
            settings,
            {"ai_enabled": "off", "enabled_languages": "English"},
        )

    def test_typing_heartbeat_sends_progress_and_stops_cleanly(self):
        async def scenario():
            telegram_bot = SimpleNamespace(send_chat_action=AsyncMock())
            task = asyncio.create_task(bot._typing_heartbeat(telegram_bot, 55))
            await asyncio.sleep(0)
            await bot._stop_background_task(task)
            return telegram_bot.send_chat_action.await_count

        self.assertEqual(asyncio.run(scenario()), 1)


    # ------------------------------------------------------------------ #
    #  AI Customer Support Feature Tests                                   #
    # ------------------------------------------------------------------ #

    def test_ask_command_handler_is_registered(self):
        """ask_command must be registered as a CommandHandler in build_application."""
        from telegram.ext import CommandHandler as CH
        app = bot.build_application("FAKE:TOKEN")
        handler_commands = []
        for group_handlers in app.handlers.values():
            for h in group_handlers:
                if isinstance(h, CH):
                    handler_commands.extend(list(h.commands))
        self.assertIn("ask", handler_commands, "/ask handler not registered in build_application()")

    def test_reset_command_handler_is_registered(self):
        """reset_command must be registered as a CommandHandler in build_application."""
        from telegram.ext import CommandHandler as CH
        app = bot.build_application("FAKE:TOKEN")
        handler_commands = []
        for group_handlers in app.handlers.values():
            for h in group_handlers:
                if isinstance(h, CH):
                    handler_commands.extend(list(h.commands))
        self.assertIn("reset", handler_commands, "/reset handler not registered in build_application()")
        self.assertIn("clear", handler_commands, "/clear alias not registered in build_application()")

    def test_clear_conversation_history_sqlite(self):
        """_clear_conversation_history deletes rows from SQLite for the given chat_id."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.sqlite3")
            with patch.object(bot, "DB_PATH", db_path):
                # Trigger schema creation by opening the DB
                bot.db().close()
                bot.add_message(1001, "user", "hello")
                bot.add_message(1001, "assistant", "hi there")
                bot.add_message(9999, "user", "other user message")
                # Verify messages exist
                history_before = bot.get_history(1001)
                self.assertEqual(len(history_before), 2)
                # Clear only chat 1001
                bot._clear_conversation_history(1001)
                history_after = bot.get_history(1001)
                self.assertEqual(len(history_after), 0, "History should be empty after clear")
                # Other user's history must be intact
                other_history = bot.get_history(9999)
                self.assertEqual(len(other_history), 1)

    def test_reset_command_replies_success(self):
        """reset_command sends a success message when history is cleared."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.sqlite3")
            with patch.object(bot, "DB_PATH", db_path):
                bot.db().close()
                bot.add_message(42, "user", "some question")
                message = SimpleNamespace(reply_text=AsyncMock())
                chat = SimpleNamespace(id=42)
                update = SimpleNamespace(effective_message=message, effective_chat=chat)
                context = SimpleNamespace()
                asyncio.run(bot.reset_command(update, context))
                message.reply_text.assert_awaited_once()
                sent = message.reply_text.await_args.args[0]
                self.assertIn("cleared", sent.lower())

    def test_reset_command_works_with_no_history(self):
        """reset_command does not crash when there is no history to clear."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.sqlite3")
            with patch.object(bot, "DB_PATH", db_path):
                bot.db().close()
                message = SimpleNamespace(reply_text=AsyncMock())
                chat = SimpleNamespace(id=777)
                update = SimpleNamespace(effective_message=message, effective_chat=chat)
                context = SimpleNamespace()
                asyncio.run(bot.reset_command(update, context))
                message.reply_text.assert_awaited_once()

    def test_ask_command_usage_when_no_args(self):
        """ask_command replies with usage instructions when called with no arguments."""
        message = SimpleNamespace(reply_text=AsyncMock())
        chat = SimpleNamespace(id=55, type="private")
        update = SimpleNamespace(effective_message=message, effective_chat=chat, effective_user=None)
        context = SimpleNamespace(args=[], application=SimpleNamespace(bot_data={}))
        asyncio.run(bot.ask_command(update, context))
        message.reply_text.assert_awaited_once()
        sent = message.reply_text.await_args.args[0]
        self.assertIn("/ask", sent)

    def test_ask_command_rejects_sensitive_input(self):
        """ask_command rejects questions containing passwords or OTPs."""
        message = SimpleNamespace(reply_text=AsyncMock())
        chat = SimpleNamespace(id=56, type="private")
        update = SimpleNamespace(effective_message=message, effective_chat=chat, effective_user=None)
        context = SimpleNamespace(args=["my", "password", "is", "secret123"], application=SimpleNamespace(bot_data={}))
        with patch.object(bot, "_contains_sensitive_input", return_value=True):
            asyncio.run(bot.ask_command(update, context))
        message.reply_text.assert_awaited_once()
        sent = message.reply_text.await_args.args[0]
        self.assertIn("password", sent.lower())

    def test_clear_conversation_history_function_exists(self):
        """_clear_conversation_history must be importable from bot module."""
        self.assertTrue(
            callable(getattr(bot, "_clear_conversation_history", None)),
            "_clear_conversation_history not found in bot module",
        )

    def test_reset_command_function_exists(self):
        """reset_command must be importable from bot module."""
        self.assertTrue(
            callable(getattr(bot, "reset_command", None)),
            "reset_command not found in bot module",
        )

    # ------------------------------------------------------------------ #
    #  iPAY AI Customer Support — Categories 1 & 2 Tests                 #
    # ------------------------------------------------------------------ #

    def test_category1_how_to_invite_english_prompt_grounding(self):
        """AI answer receives Category 1 instructions for how to invite in English."""
        async def response_stream():
            yield SimpleNamespace(text="Open iPAY App, go to Team section, and share your referral link.")

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat1-invite.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "How to invite someone to iPAY?",
                    501,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        self.assertIn("Team", answer)
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Team section", instructions)
        self.assertIn("referral link", instructions)
        self.assertIn("complete registration", instructions)

    def test_category1_missing_referral_reward_route(self):
        """AI receives the exact in-app route for missing referral reward."""
        async def response_stream():
            yield SimpleNamespace(
                text="Navigate to Assets -> Bonus -> Referral Banner -> View Detail to check and claim."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat1-missing.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Referral bonus not received",
                    502,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Assets → Bonus → Referral Banner → View Detail", instructions)
        self.assertIn("₹100", instructions)
        self.assertIn("₹50", instructions)
        self.assertIn("15 orders", instructions)

    def test_category1_telugu_query_multilingual_handling(self):
        """AI receives Telugu query and system prompt enforces replying in Telugu."""
        async def response_stream():
            yield SimpleNamespace(
                text="మీ రిఫరల్ బోనస్ కోసం iPAY యాప్ లో Assets -> Bonus -> Referral Banner -> View Detail కి వెళ్ళండి."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat1-telugu.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "నా రిఫరల్ బోనస్ రాలేదు",
                    503,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        self.assertIn("Assets", answer)
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Telugu", instructions)
        self.assertIn("SAME LANGUAGE", instructions)
        self.assertIn("నా రిఫరల్ బోనస్ రాలేదు", instructions)

    def test_category1_hinglish_misspelling_and_mixed_language(self):
        """AI receives misspelled Hinglish query and contains the 15 orders requirement."""
        async def response_stream():
            yield SimpleNamespace(
                text="Invited user ko 15 orders pure karne honge, reward automatically credit ho jayega."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat1-hinglish.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Referal amout kab milega?",
                    504,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("15 orders", instructions)
        self.assertIn("Referal amout kab milega?", instructions)
        self.assertIn("automatically", instructions)

    def test_category1_slang_and_informal_typing(self):
        """AI handles informal slang 'How to invite frnd' with Team section guidance."""
        async def response_stream():
            yield SimpleNamespace(
                text="Open iPAY App -> Team section and share your referral link."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat1-slang.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "How to invite frnd",
                    505,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("How to invite frnd", instructions)
        self.assertIn("Team section", instructions)

    def test_category2_what_is_ipay_commission_example(self):
        """AI receives Category 2 definition of iPAY with exact ₹1,000 / ₹1,040 4% example."""
        async def response_stream():
            yield SimpleNamespace(
                text="iPAY is an application where users earn money by placing orders. Example: ₹1,000 order = ₹1,040 with 4% commission."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat2-whatis.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "What is iPAY?",
                    506,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("earn money by placing orders", instructions)
        self.assertIn("1,040", instructions)
        self.assertIn("4% commission", instructions)

    def test_category2_hindi_support_kaha_milega(self):
        """AI handles Hindi query 'support kaha milega' with 24/7 admin support context."""
        async def response_stream():
            yield SimpleNamespace(
                text="Aap official group ya admin DM se 24/7 support le sakte hain. Usual response time 3-5 minutes hai."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat2-kaha.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "support kaha milega",
                    507,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("support kaha milega", instructions)
        self.assertIn("24/7", instructions)
        self.assertIn("3–5 minutes", instructions)

    def test_category2_reporting_problem_information_required(self):
        """Reporting problems specifies UID, screenshot, explanation, and forbids passwords/OTPs."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("UID", instructions)
        self.assertIn("Screenshot of the relevant issue", instructions)
        self.assertIn("Clear explanation of the problem", instructions)
        self.assertIn("Never request passwords, OTPs, UPI PINs", instructions)

    def test_ai_support_unknown_question_guides_to_human_support(self):
        """AI rules require escalating unresolved or account-specific matters to human support."""
        instructions = " ".join(bot.SYSTEM_RULES.split())
        self.assertIn("contact human support", instructions)
        self.assertIn("official group or admin DM", instructions)

    def test_ai_support_prompt_requires_direct_natural_text_responses(self):
        instructions = " ".join(bot.SYSTEM_RULES.split())
        self.assertIn("Answer the exact question first", instructions)
        self.assertIn("ask one short clarification question", instructions)
        self.assertIn("Never attach or imply custom support menus", instructions)
        self.assertIn("Use normal text by default", instructions)

    def test_ai_support_prompt_requires_short_context_aware_replies(self):
        instructions = " ".join(bot.SYSTEM_RULES.split())
        self.assertIn("1–3 short sentences", instructions)
        self.assertIn("complete message", instructions)
        self.assertIn("previous relevant context", instructions)
        self.assertIn("Ask only one necessary question", instructions)

    def test_ai_api_fallback_reply_has_no_support_keyboard(self):
        from google.genai.errors import APIError
        guide = self.make_guide()
        message = SimpleNamespace(
            text="iPAY, how do I fix a withdrawal problem?",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=7712,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=992),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=992),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": guide, "gemini_client": SimpleNamespace()}
            )
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "no-keyboard-fallback.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=APIError(503, "API unavailable")),
        ):
            asyncio.run(bot.ai_reply(update, context))
        kwargs = message.reply_text.await_args.kwargs
        self.assertNotIn("reply_markup", kwargs)
        self.assertEqual(
            message.reply_text.await_args.args[0],
            bot.AI_UNAVAILABLE_MESSAGE,
        )

    def test_ask_api_failure_returns_short_plain_text(self):
        message = SimpleNamespace(
            reply_to_message=None,
            reply_text=AsyncMock(),
            message_id=7720,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=993),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=993),
        )
        context = SimpleNamespace(
            args=["my", "payment", "failed"],
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "gemini_client": SimpleNamespace(),
                    "last_message_at": {},
                }
            ),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "ask-api-failure.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=TimeoutError),
        ):
            asyncio.run(bot.ask_command(update, context))

        message.reply_text.assert_awaited_once_with(bot.AI_UNAVAILABLE_MESSAGE)

    def test_plain_text_help_without_ipay_question_is_ignored(self):
        message = SimpleNamespace(
            text="help",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=7721,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=994),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=994),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": self.make_guide(), "processed_ai_messages": {}}
            ),
            bot=SimpleNamespace(username="ipaybot"),
        )
        asyncio.run(bot.ai_reply(update, context))

        message.reply_text.assert_not_awaited()

    def test_ai_support_api_failure_fallback_for_referral_query(self):
        """When Gemini API fails on a referral query, ai_reply catches error and returns helpful fallback."""
        from google.genai.errors import APIError
        guide = self.make_guide()
        message = SimpleNamespace(
            text="iPAY, how to invite friend and get referral bonus?",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=7711,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=991),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=991),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "guide": guide,
                    "gemini_client": SimpleNamespace(),
                }
            )
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "api-fail-referral.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=APIError(503, "API unavailable")),
        ):
            asyncio.run(bot.ai_reply(update, context))
        message.reply_text.assert_awaited_once()
        sent_text = message.reply_text.await_args.args[0]
        self.assertEqual(sent_text, bot.AI_UNAVAILABLE_MESSAGE)

    def test_ai_support_api_failure_fallback_for_general_support(self):
        """When Gemini API fails on a general support query, ai_reply catches error and returns general support fallback."""
        from google.genai.errors import APIError
        guide = self.make_guide()
        message = SimpleNamespace(
            text="what is ipay and how do I contact support?",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=7712,
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=992),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=992),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "guide": guide,
                    "gemini_client": SimpleNamespace(),
                }
            )
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "api-fail-general.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=APIError(408, "API timeout")),
        ):
            asyncio.run(bot.ai_reply(update, context))
        message.reply_text.assert_awaited_once()
        sent_text = message.reply_text.await_args.args[0]
        self.assertEqual(sent_text, bot.AI_UNAVAILABLE_MESSAGE)

    def test_multilingual_terms_in_guide_retrieve(self):
        """Guide retrieval correctly expands and matches Telugu, Hindi, Tamil, Kannada, and Malayalam terms."""
        project_root = Path(__file__).resolve().parents[1]
        guide = Guide(
            project_root / "I_PAY_User_Guide.pdf",
            self.knowledge_path,
            self.root / "multi-terms",
        )
        # Telugu referral
        telugu_pages = guide.retrieve("నా రిఫరల్ బోనస్ రాలేదు", top_k=2)
        self.assertTrue(telugu_pages, "Telugu referral should retrieve pages")
        # Hindi referral
        hindi_pages = guide.retrieve("रेफरल बोनस कब मिलेगा", top_k=2)
        self.assertTrue(hindi_pages, "Hindi referral should retrieve pages")
        # Tamil support
        tamil_pages = guide.retrieve("உதவி எங்கே கிடைக்கும்", top_k=2)
        self.assertTrue(tamil_pages, "Tamil support should retrieve pages")
        # Kannada support
        kannada_pages = guide.retrieve("ಸಹಾಯ ಎಲ್ಲಿ ಸಿಗುತ್ತದೆ", top_k=2)
        self.assertTrue(kannada_pages, "Kannada support should retrieve pages")
        # Malayalam referral
        malayalam_pages = guide.retrieve("റഫറൽ ബോണസ് ലഭിച്ചില്ല", top_k=2)
        self.assertTrue(malayalam_pages, "Malayalam referral should retrieve pages")

    # ------------------------------------------------------------------ #
    #  iPAY AI Support — Categories 4 & 5 (Payment & Withdrawal) Tests   #
    # ------------------------------------------------------------------ #

    def test_category4_payment_deducted_not_credited_prompt_grounding(self):
        """AI receives instructions to check payment app status and contact support."""
        async def response_stream():
            yield SimpleNamespace(
                text="Please check your payment app status (Pending/Failed/Successful) and contact Customer Support if needed."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat4-deducted.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "My payment deducted but not credited.",
                    601,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        self.assertIn("payment app status", answer)
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("MONEY DEDUCTED BUT NOT CREDITED", instructions)
        self.assertIn("check the payment status in their payment application", instructions)

    def test_category4_telugu_payment_success_balance_raledu(self):
        """AI handles Telugu query 'Payment success aindi kani balance raledu.' and grounds in Telugu."""
        async def response_stream():
            yield SimpleNamespace(
                text="పేమెంట్ యాప్‌లో స్టేటస్ చెక్ చేయండి మరియు కస్టమర్ సపోర్ట్‌కి పేమెంట్ స్క్రీన్‌షాట్, ఆర్డర్ వివరాలు అందించండి."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat4-telugu.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Payment success aindi kani balance raledu.",
                    602,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Payment success aindi kani balance raledu", instructions)
        self.assertIn("SAME LANGUAGE", instructions)

    def test_category4_hindi_payment_kat_gaya_prompt_grounding(self):
        """AI handles Hindi query 'मेरा पेमेंट कट गया लेकिन क्रेडिट नहीं हुआ।'."""
        async def response_stream():
            yield SimpleNamespace(
                text="अपने पेमेंट ऐप में स्टेटस चेक करें और कस्टमर सपोर्ट से पेमेंट स्क्रीनशॉट व आर्डर डिटेल्स के साथ संपर्क करें।"
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat4-hindi.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "मेरा पेमेंट कट गया लेकिन क्रेडिट नहीं हुआ।",
                    603,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("मेरा पेमेंट कट गया लेकिन क्रेडिट नहीं हुआ", instructions)

    def test_category4_pending_payment_bank_provider_instruction(self):
        """AI does not falsely claim iPAY resolves bank-pending transactions."""
        instructions = " ".join(bot.SYSTEM_RULES.split())
        self.assertIn("PENDING PAYMENT", instructions)
        self.assertIn("advise them to contact their bank/payment provider", instructions)
        self.assertIn("Do not falsely claim that iPAY can control", instructions)

    def test_category4_missing_payment_proof_bills_section(self):
        """AI instructs users to use the Bills section for payment proof."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("MISSING PAYMENT PROOF", instructions)
        self.assertIn("Bills section", instructions)

    def test_category4_supported_wallets_payin_vs_withdrawal_distinction(self):
        """AI must not claim pay-in wallets are confirmed withdrawal methods."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("PhonePe", instructions)
        self.assertIn("Paytm", instructions)
        self.assertIn("MobiKwik", instructions)
        self.assertIn("Freecharge", instructions)
        self.assertIn("Google Pay Business", instructions)
        self.assertIn("Do not incorrectly claim that all these wallets are confirmed withdrawal methods", instructions)

    def test_category5_minimum_and_maximum_withdrawal_limits(self):
        """Category 5 defines minimum ₹100 and points-based maximum."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("Minimum withdrawal amount: ₹100", instructions)
        self.assertIn("maximum withdrawal depends on the user's available points", instructions)
        self.assertIn("Never invent a maximum amount", instructions)

    def test_category5_timings_normal_vs_withdrawal_pending(self):
        """Category 5 defines 5-10 min normal withdrawal and 10-15 min withdrawal pending."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("5–10 minutes", instructions)
        self.assertIn("WITHDRAWAL_PENDING", instructions)
        self.assertIn("10–15 minutes", instructions)
        self.assertIn("pending payment from another user", instructions)

    def test_category5_locked_withdrawal_resolution_relink_wallet(self):
        """Locked withdrawal guides users to relink their wallet."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("WITHDRAWAL_LOCKED", instructions)
        self.assertIn("Guide the user to relink their wallet", instructions)
        self.assertIn("unstable connection or logging out", instructions)

    def test_category5_failed_withdrawal_and_cancellation(self):
        """Failed withdrawal places a new order; cancellation policy is not invented."""
        instructions = bot.SYSTEM_RULES
        self.assertIn("WITHDRAWAL FAILED", instructions)
        self.assertIn("A new order will be placed", instructions)
        self.assertIn("WITHDRAWAL CANCELLATION", instructions)
        self.assertIn("No confirmed cancellation policy is provided", instructions)

    def test_category5_hindi_withdrawal_pending_hai(self):
        """AI handles Hindi query 'Withdrawal pending hai.' with ~10-15 min pending context."""
        async def response_stream():
            yield SimpleNamespace(
                text="Withdrawal order process ho raha hai aur dusre user ke payment ke liye pending hai (~10–15 minutes)."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat5-pending-hindi.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Withdrawal pending hai.",
                    604,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Withdrawal pending hai", instructions)

    def test_category5_telugu_withdraw_avvatledu_bro(self):
        """AI handles Telugu slang 'Withdraw avvatledu bro.' with ₹100 minimum & 5-10 min normal context."""
        async def response_stream():
            yield SimpleNamespace(
                text="Minimum withdrawal ₹100, maximum points aadharanga untundi (~5–10 minutes normal ga)."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat5-avvatledu.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Withdraw avvatledu bro.",
                    605,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Withdraw avvatledu bro", instructions)

    def test_category5_telugu_order_lock_relink_wallet(self):
        """AI handles Telugu query 'Order lock ayindi ela solve cheyali?' guiding to relink wallet."""
        async def response_stream():
            yield SimpleNamespace(
                text="iPAY యాప్‌లో మీ వాలెట్‌ను రీలింక్ (relink) చేయండి."
            )

        generate = AsyncMock(return_value=response_stream())
        gemini_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate)
            )
        )
        with patch.object(bot, "DB_PATH", self.root / "cat5-lock-telugu.sqlite3"):
            answer, _ = asyncio.run(
                bot._ai_answer(
                    "Order lock ayindi ela solve cheyali?",
                    606,
                    self.make_guide(),
                    gemini_client=gemini_client,
                )
            )
        instructions = generate.await_args.kwargs["config"].system_instruction
        self.assertIn("Order lock ayindi ela solve cheyali?", instructions)

    def test_category4_and_5_api_failure_fallbacks_are_short_and_honest(self):
        """A Gemini outage does not trigger generic or unsupported payment guidance."""
        from google.genai.errors import APIError
        guide = self.make_guide()
        # Payment failure query
        msg_pay = SimpleNamespace(
            text="iPAY, money deducted but not credited?",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=8801,
        )
        upd_pay = SimpleNamespace(
            effective_message=msg_pay,
            effective_user=SimpleNamespace(id=993),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=993),
        )
        ctx = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"guide": guide, "gemini_client": SimpleNamespace()}
            )
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "api-fail-p4.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=APIError(503, "API unavailable")),
        ):
            asyncio.run(bot.ai_reply(upd_pay, ctx))
        msg_pay.reply_text.assert_awaited_once()
        pay_text = msg_pay.reply_text.await_args.args[0]
        self.assertEqual(pay_text, bot.AI_UNAVAILABLE_MESSAGE)

        # Withdrawal failure query
        msg_wth = SimpleNamespace(
            text="iPAY, what is the minimum withdraw amount?",
            caption=None,
            photo=[],
            document=None,
            reply_text=AsyncMock(),
            message_id=8802,
        )
        upd_wth = SimpleNamespace(
            effective_message=msg_wth,
            effective_user=SimpleNamespace(id=994),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=994),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "api-fail-p5.sqlite3"),
            patch.object(bot, "_ai_answer", side_effect=APIError(503, "API unavailable")),
        ):
            asyncio.run(bot.ai_reply(upd_wth, ctx))
        msg_wth.reply_text.assert_awaited_once()
        wth_text = msg_wth.reply_text.await_args.args[0]
        self.assertEqual(wth_text, bot.AI_UNAVAILABLE_MESSAGE)

    def test_is_group_message_for_bot_advanced_detection(self):
        """Tests that _is_group_message_for_bot recognizes drag-replies and various ipaybot mentions."""
        bot_user = SimpleNamespace(id=777, username="ipaybot")

        # 1. Swiping right / dragging to reply to a bot message
        drag_reply = SimpleNamespace(
            text="How do I solve this?",
            reply_to_message=SimpleNamespace(
                from_user=SimpleNamespace(id=777, is_bot=True, username="ipaybot"),
                text="Order locked: relink your wallet in the iPAY app.",
            ),
        )
        self.assertTrue(bot._is_group_message_for_bot(drag_reply, bot_user))

        # A reply to a different bot is not an address to this bot.
        drag_reply_alt = SimpleNamespace(
            text="why?",
            reply_to_message=SimpleNamespace(
                from_user=SimpleNamespace(id=888, is_bot=True, username="ipay_support_bot"),
                text="Withdrawal pending: waiting for another user.",
            ),
        )
        self.assertFalse(bot._is_group_message_for_bot(drag_reply_alt, bot_user))

        # A bot name without an @ mention is ordinary group text.
        plain_mention = SimpleNamespace(
            text="ipaybot how can I invite friends?",
            reply_to_message=None,
        )
        self.assertFalse(bot._is_group_message_for_bot(plain_mention, bot_user))

        # A direct @mention is recognized, but a username prefix is not.
        tag_mention = SimpleNamespace(
            text="@ipaybot, what is minimum withdrawal?",
            reply_to_message=None,
        )
        self.assertTrue(bot._is_group_message_for_bot(tag_mention, bot_user))
        prefixed_username = SimpleNamespace(
            text="@ipaybotty what is minimum withdrawal?",
            reply_to_message=None,
        )
        self.assertFalse(bot._is_group_message_for_bot(prefixed_username, bot_user))

        # 5. Unrelated group message
        unrelated = SimpleNamespace(
            text="good morning everyone in group",
            reply_to_message=None,
        )
        self.assertFalse(bot._is_group_message_for_bot(unrelated, bot_user))

    def test_ai_reply_incorporates_dragged_message_context(self):
        """When a user drags/replies to a message, ai_reply forwards the quoted text as context."""
        replied_msg = SimpleNamespace(
            text="Withdrawal locked: your order wallet may become locked due to unstable connection.",
            from_user=SimpleNamespace(id=777, is_bot=True),
        )
        message = SimpleNamespace(
            text="iPAY, why is this locked and how to fix?",
            message_id=9001,
            reply_to_message=replied_msg,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=321),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=321),
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(id=777, username="ipaybot"),
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "last_message_at": {},
                }
            ),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "drag-context.sqlite3"),
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("Relink your wallet in the app.", [])),
            ) as ai_answer,
            patch.object(bot, "add_message"),
        ):
            asyncio.run(bot.ai_reply(update, context))

        ai_answer.assert_awaited_once()
        forwarded_question = ai_answer.await_args.args[0]
        self.assertIn("[Context - Replying to:", forwarded_question)
        self.assertIn("Withdrawal locked", forwarded_question)
        self.assertIn("iPAY, why is this locked and how to fix?", forwarded_question)

    def test_ask_command_incorporates_dragged_message_context(self):
        """When /ask is used while replying to a message, the dragged message context is forwarded."""
        replied_msg = SimpleNamespace(
            text="Referral reward requires 15 orders after registration.",
            from_user=SimpleNamespace(id=777),
        )
        message = SimpleNamespace(
            text="/ask how many orders are needed?",
            message_id=9002,
            reply_to_message=replied_msg,
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=322),
            effective_chat=SimpleNamespace(type=bot.ChatType.PRIVATE, id=322),
        )
        context = SimpleNamespace(
            args=["how", "many", "orders", "are", "needed?"],
            bot=SimpleNamespace(id=777, username="ipaybot"),
            application=SimpleNamespace(
                bot_data={
                    "guide": self.make_guide(),
                    "last_message_at": {},
                }
            ),
        )
        with (
            patch.object(bot, "DB_PATH", self.root / "ask-drag.sqlite3"),
            patch.object(
                bot,
                "_ai_answer",
                new=AsyncMock(return_value=("15 orders are required.", [])),
            ) as ai_answer,
            patch.object(bot, "add_message"),
        ):
            asyncio.run(bot.ask_command(update, context))

        ai_answer.assert_awaited_once()
        forwarded_question = ai_answer.await_args.args[0]
        self.assertIn("[Context - Replying to:", forwarded_question)
        self.assertIn("Referral reward requires 15 orders", forwarded_question)
        self.assertIn("how many orders are needed?", forwarded_question)

    def test_system_rules_prioritize_concise_contextual_answers(self):
        """Short replies override the previous conflicting complete-answer directive."""
        self.assertIn("QUESTION UNDERSTANDING AND CONCISE ANSWERS", bot.SYSTEM_RULES)
        self.assertIn("1–3 short sentences", bot.SYSTEM_RULES)
        self.assertIn("only the verified details needed", bot.SYSTEM_RULES)
        self.assertNotIn("Never provide half-answers", bot.SYSTEM_RULES)
        self.assertNotIn("PROVIDING FULL, COMPLETE, AND ACTIONABLE ANSWERS", bot.SYSTEM_RULES)

    def test_category_6_and_7_in_system_rules_and_knowledge(self):
        """Verify Category 6 (Technical Errors) and Category 7 (Wallet Issues) are configured in SYSTEM_RULES."""
        self.assertIn("CATEGORY 6 — TECHNICAL ERRORS", bot.SYSTEM_RULES)
        self.assertIn("74a941d5-c22a-46e4-8b72-5828ceb4aa54", bot.SYSTEM_RULES)
        self.assertIn("technical_error", bot.SYSTEM_RULES)
        self.assertIn("CATEGORY 7 — WALLET ISSUES", bot.SYSTEM_RULES)
        self.assertIn("8e6b0e9e-08e6-4bbb-bd6e-10866061f653", bot.SYSTEM_RULES)
        self.assertIn("wallet", bot.SYSTEM_RULES)
        self.assertIn("Tools section below the bar", bot.SYSTEM_RULES)
        self.assertIn("24 hours", bot.SYSTEM_RULES)

    def test_category_6_technical_errors_ai_queries(self):
        """Test AI answering for Category 6 technical errors across English, Telugu, and typos."""
        fake_client = self.make_gemini_client("Check your network connection. Try switching to another network.")
        with patch.object(bot, "DB_PATH", self.root / "tech-err.sqlite3"):
            ans_load, _ = asyncio.run(bot._ai_answer("My app is not opening.", 1001, self.make_guide(), gemini_client=fake_client))
            self.assertIn("network", ans_load.lower())

            fake_client2 = self.make_gemini_client("Wait for some time and try again.")
            ans_crash, _ = asyncio.run(bot._ai_answer("App crashing.", 1002, self.make_guide(), gemini_client=fake_client2))
            self.assertIn("wait", ans_crash.lower())

            fake_client3 = self.make_gemini_client("నెట్‌వర్క్ కనెక్షన్ చెక్ చేసి వేరే నెట్‌వర్క్‌కి మారండి.")
            ans_tel, _ = asyncio.run(bot._ai_answer("App open avvatledu.", 1003, self.make_guide(), gemini_client=fake_client3))
            self.assertTrue(len(ans_tel) > 0)

    def test_category_7_wallet_issues_ai_queries(self):
        """Test AI answering for Category 7 wallet issues across English, Telugu, and code-mixing."""
        fake_client = self.make_gemini_client("Go to the Tools section below the bar, click Add, and add your wallet.")
        with patch.object(bot, "DB_PATH", self.root / "wallet-issues.sqlite3"):
            ans_add, _ = asyncio.run(bot._ai_answer("How to add wallet?", 2001, self.make_guide(), gemini_client=fake_client))
            self.assertIn("tools", ans_add.lower())

            fake_client2 = self.make_gemini_client("It is not possible to permanently remove a wallet once bound. You can log out.")
            ans_rem, _ = asyncio.run(bot._ai_answer("Can I permanently remove my wallet?", 2002, self.make_guide(), gemini_client=fake_client2))
            self.assertIn("not possible to permanently remove", ans_rem.lower())

            fake_client3 = self.make_gemini_client("If your wallet is still locked after 24 hours, contact customer support.")
            ans_lock, _ = asyncio.run(bot._ai_answer("Wallet locked for 24 hours.", 2003, self.make_guide(), gemini_client=fake_client3))
            self.assertIn("customer support", ans_lock.lower())

    def test_conversational_casual_and_follow_up_chat(self):
        """Test conversational replies for small-talk, ambiguity clarification, and follow-ups."""
        guide = self.make_guide()
        # 1. Casual small talk via fallback
        ans_how = bot._ai_unavailable_answer("How are you?", guide)
        self.assertIn("doing well", ans_how.lower())

        ans_there = bot._ai_unavailable_answer("Are you there?", guide)
        self.assertIn("here", ans_there.lower())

        ans_thanks = bot._ai_unavailable_answer("Thanks", guide)
        self.assertIn("welcome", ans_thanks.lower())

        ans_ok = bot._ai_unavailable_answer("Ok", guide)
        self.assertIn("alright", ans_ok.lower())

        # 2. Ambiguity clarification
        ans_prob = bot._ai_unavailable_answer("Problem", guide)
        self.assertIn("what isn't working exactly", ans_prob.lower())

        # 3. Follow-up troubleshooting failure
        ans_follow = bot._ai_unavailable_answer("I tried that but still not working", guide)
        self.assertIn("customer support", ans_follow.lower())

    def test_category_6_and_7_fallbacks_when_ai_unavailable(self):
        """Test that offline fallbacks correctly handle technical and wallet issues."""
        guide = self.make_guide()
        # Technical error fallback
        fb_tech = bot._ai_unavailable_answer("My app is crashing and not loading", guide)
        self.assertIn("technical troubleshooting", fb_tech.lower())
        self.assertIn("switching to another network", fb_tech.lower())

        # Wallet issue fallback
        fb_wallet = bot._ai_unavailable_answer("My wallet is locked, how to add wallet or relink", guide)
        self.assertIn("wallet troubleshooting", fb_wallet.lower())
        self.assertIn("tools section", fb_wallet.lower())
        self.assertIn("24 hours", fb_wallet.lower())

    def test_multi_user_conversation_isolation(self):
        """Ensure conversations between two different users remain completely isolated."""
        with patch.object(bot, "DB_PATH", self.root / "isolation-test.sqlite3"):
            user1_id = 9101
            user2_id = 9102

            bot.add_message(user1_id, "user", "My wallet is locked")
            bot.add_message(user1_id, "assistant", "Please relink your wallet in the Tools section.")

            bot.add_message(user2_id, "user", "How to invite friends?")
            bot.add_message(user2_id, "assistant", "Go to the Team section to find your referral link.")

            hist1 = bot.get_history(user1_id)
            hist2 = bot.get_history(user2_id)

            self.assertEqual(len(hist1), 2)
            self.assertEqual(len(hist2), 2)
            self.assertIn("wallet", hist1[0]["content"].lower())
            self.assertNotIn("referral", hist1[0]["content"].lower())
            self.assertIn("invite", hist2[0]["content"].lower())
            self.assertNotIn("wallet", hist2[0]["content"].lower())


if __name__ == "__main__":
    unittest.main()
