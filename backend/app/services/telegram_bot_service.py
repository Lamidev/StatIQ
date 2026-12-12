"""
StatIQ Autonomous Telegram Bot Service
======================================
Enables complete remote control of StatIQ directly from Telegram:
- On-demand AI Accumulator generation by Target Odds (/odds 1.5, /odds 5.0, etc.)
- On-demand AI Accumulator generation by Game Count (/games 10, /games 12)
- On-demand Daily Elite Rollover (/rollover)
- External Ticket Trimmer / Risk Purge (/trim <code>, /remove <code>)
- Multi-Ticket generation with Strict Zero-Overlap Guarantee (2 tickets of 10-12 games each)
- Direct SportyBet code & URL recognition with interactive 1-tap inline buttons
- Strict 1.15 minimum odds floor enforced on every selection
"""

import os
import re
import html
import time
import math
import json
import asyncio
import logging
import threading
import tempfile
import collections
from typing import Dict, Any, List, Optional, Tuple

import httpx

from app.services.time_horizon_service import TimeHorizonService

logger = logging.getLogger("statiq.telegram_bot")


def _esc(val: Any) -> str:
    """Escapes string safely for Telegram HTML parse mode."""
    if val is None:
        return ""
    return html.escape(str(val))


class StatIQTelegramBot:
    """
    Standalone long-polling Telegram Bot daemon for StatIQ.
    Requires no external telegram library; runs natively via HTTPX.
    Includes strict multi-process deduplication and update tracking.
    """

    def __init__(self):
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_update_id = 0
        self._processed_msg_keys = collections.deque(maxlen=2000)
        self._processed_msg_keys_set = set()
        self._processed_cq_ids = collections.deque(maxlen=2000)
        self._processed_cq_ids_set = set()
        self._lock_file = None

    def _acquire_process_lock(self) -> bool:
        """
        Cross-worker file lock: Ensures only 1 process/worker on the server
        runs the Telegram long-polling worker to prevent duplicate deliveries.
        Includes automatic stale-PID recovery if previous process was killed.
        """
        lock_path = os.path.join(tempfile.gettempdir(), "statiq_telegram_bot.lock")
        my_pid = os.getpid()
        try:
            if os.name == "nt":
                self._lock_file = open(lock_path, "a+")
                import msvcrt
                try:
                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    return True
                except (IOError, OSError):
                    return False
            else:
                import fcntl
                self._lock_file = open(lock_path, "a+")
                try:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._lock_file.seek(0)
                    self._lock_file.truncate()
                    self._lock_file.write(str(my_pid))
                    self._lock_file.flush()
                    return True
                except (IOError, OSError):
                    # Check if the process holding the lock is actually alive
                    try:
                        with open(lock_path, "r") as rf:
                            content = rf.read().strip()
                        if content and content.isdigit():
                            holding_pid = int(content)
                            if holding_pid == my_pid:
                                return True
                            # If holding_pid is alive, another worker really is running
                            os.kill(holding_pid, 0)
                            return False
                    except (OSError, ValueError):
                        pass

                    # The holding process is dead, corrupt, or missing: break the stale lock
                    try:
                        if os.path.exists(lock_path):
                            os.remove(lock_path)
                        self._lock_file = open(lock_path, "a+")
                        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self._lock_file.write(str(my_pid))
                        self._lock_file.flush()
                        return True
                    except Exception:
                        pass
                    return False
        except Exception as e:
            logger.warning(f"[TelegramBot] Process lock check note: {e}")
            return True

    @property
    def bot_token(self) -> str:
        token = (os.getenv("TELEGRAM_BOT_TOKEN", "").replace('"', '').strip())
        if not token:
            try:
                from pathlib import Path
                from dotenv import load_dotenv
                env_file = Path(__file__).resolve().parent.parent.parent / ".env"
                if env_file.exists():
                    load_dotenv(env_file)
                token = os.getenv("TELEGRAM_BOT_TOKEN", "").replace('"', '').strip()
            except Exception:
                pass
        return token

    @property
    def base_url(self) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}"

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        parse_mode: str = "HTML"
    ) -> Optional[Dict[str, Any]]:
        """Sends an HTML formatted message with optional inline keyboard. Safely splits if > 4000 chars."""
        if not text:
            return None

        # Automatically chunk long messages to protect against Telegram's 4096 character limit
        if len(text) > 4000:
            lines = text.split("\n")
            chunks = []
            curr = []
            curr_len = 0
            for l in lines:
                if curr_len + len(l) + 1 > 3800:
                    chunks.append("\n".join(curr))
                    curr = [l]
                    curr_len = len(l)
                else:
                    curr.append(l)
                    curr_len += len(l) + 1
            if curr:
                chunks.append("\n".join(curr))

            res = None
            for idx, ch in enumerate(chunks):
                markup = reply_markup if idx == len(chunks) - 1 else None
                reply_to = reply_to_message_id if idx == 0 else None
                res = self._send_single_message(chat_id, ch, markup, reply_to, parse_mode)
            return res

        return self._send_single_message(chat_id, text, reply_markup, reply_to_message_id, parse_mode)

    def _send_single_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        parse_mode: str = "HTML"
    ) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": False
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id:
            payload["reply_to_message_id"] = reply_to_message_id

        for attempt in range(3):
            try:
                with httpx.Client(timeout=25.0) as client:
                    r = client.post(url, json=payload)
                    if r.status_code == 200:
                        return r.json().get("result")
                    else:
                        logger.warning(f"[TelegramBot] sendMessage failed (attempt {attempt+1}): {r.status_code} - {r.text}")
            except Exception as e:
                logger.warning(f"[TelegramBot] Attempt {attempt+1} error sending message: {e}")
                time.sleep(1.0)
        return None

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None):
        """Acknowledges button press."""
        url = f"{self.base_url}/answerCallbackQuery"
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(url, json=payload)
        except Exception as e:
            logger.warning(f"[TelegramBot] answerCallbackQuery error: {e}")

    def send_chat_action(self, chat_id: int | str, action: str = "typing"):
        """Sends a 'typing' status while crunching algorithms."""
        url = f"{self.base_url}/sendChatAction"
        try:
            with httpx.Client(timeout=5.0) as client:
                client.post(url, json={"chat_id": chat_id, "action": action})
        except Exception:
            pass

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML"
    ) -> Optional[Dict[str, Any]]:
        """Edits an existing message text and inline keyboard in-place, falling back to send_message if needed."""
        url = f"{self.base_url}/editMessageText"
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=10.0) as client:
                r = client.post(url, json=payload)
                if r.status_code == 200:
                    return r.json().get("result")
        except Exception as e:
            logger.debug(f"[TelegramBot] editMessageText fallback to send_message: {e}")
        return self.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)

    # ─────────────────────────────────────────────────────────────────────────
    # Command & Message Handlers
    # ─────────────────────────────────────────────────────────────────────────

    def handle_start_or_help(self, chat_id: int | str):
        """Sends main StatIQ control panel menu."""
        msg = (
            "🤖 <b>Welcome to StatIQ AI Football Intelligence Engine</b>\n\n"
            "Control all StatIQ betting engines directly from Telegram without opening the web app:\n\n"
            "⚙️ <b>Daily VIP Automation (10:00 AM WAT Dispatch):</b>\n"
            "• <code>/auto</code> — View automation status & 1-tap toggles (1.50x, 5.0x, 10.0x)\n"
            "• <code>/dispatch</code> — <b>Run & dispatch today's slips immediately</b>\n"
            "• 🔒 <i>Zero-Overlap Guarantee: All daily tickets share 0 common fixtures!</i>\n\n"
            "🎯 <b>On-Demand Accumulators (Zero-Overlap Guarantee):</b>\n"
            "• <code>/duo</code> or <code>/5and10</code> — <b>Simultaneously books 1x 5.0x + 1x 10.0x slips (0 shared matches!)</b>\n"
            "• <code>/odds 5 10</code> — Multi-target generator (e.g. 5.0x & 10.0x simultaneously)\n"
            "• <code>/5odds</code> — 5.0x Precision Multiplier (5–7 vetted legs)\n"
            "• <code>/10odds</code> — 10.0x Mega Multiplier (8–10 high-conviction legs)\n"
            "• <i>Sequential Insulation:</i> Running <code>/5odds</code> then <code>/10odds</code> automatically excludes previously booked games!\n\n"
            "🎯 <b>Generate by Target Odds (1 or 2 Zero-Overlap Slips):</b>\n"
            "• <code>/odds 1.5</code> — 1.50x Banker Multiplier (2–3 banker legs)\n"
            "• <code>/odds 1.5 2 tickets</code> — <b>2 Variant Slips (Zero Overlap!)</b>\n"
            "• <code>/odds 5.0 2 tickets</code> — 2 Multiplier Slips (100% Unique Fixtures)\n\n"
            "🌍 <b>Multi-Day Horizon Accumulators:</b>\n"
            "• <code>/weekend 50</code> — Weekend Longshot (Friday–Sunday top flights, 50x–100x)\n"
            "• <code>/ucl 25</code> — Midweek Champions League / European Cups Slip\n\n"
            "🚀 <b>On-Demand Rollover:</b>\n"
            "• <code>/rollover</code> — Instant 1.50x Banker Rollover Slip (2–3 Legs, Zero 1-0 traps)\n\n"
            "🥅 <b>Dedicated Goal Kicks 2.0x Rollover Engine:</b>\n"
            "• <code>/goalkicks under</code> or <code>/gk under</code> — <b>2.0x FT Goal Kicks UNDER (Fortress)</b>\n"
            "• <code>/goalkicks over</code> or <code>/gk over</code> — <b>2.0x FT Goal Kicks OVER (Floor)</b>\n"
            "• <code>/goalkicks</code> or <code>/gk</code> — <b>Daily 2.0x Goal Kicks Suite (Both Slips)</b>\n"
            "• <code>/goalkicks 5</code> or <code>/gk 10</code> — Custom Multiplier Goal Kicks Slip\n\n"
            "⚽ <b>Generate by Match Count (1 or 2 Zero-Overlap Slips):</b>\n"
            "• <code>/games 10</code> — Top 10 High-Confidence Matches (1 Slip)\n"
            "• <code>/games 10 2 tickets</code> — <b>2 Variant Slips of 10 Matches Each</b>\n"
            "• <code>/games 12 2 tickets</code> — 2 Variant Slips of 12 Matches Each\n\n"
            "🛡️ <b>Purge Bettor's Code As-Is (/remove):</b>\n"
            "Purges 50-50 traps, underdogs, and sub-1.15 legs while preserving bettor's exact picks:\n"
            "• <code>/remove CODE 15 games 2 tickets</code> ➔ <i>Extracts 2 Zero-Overlap Slips of 15 games!</i>\n"
            "• <code>/remove CODE</code> ➔ <i>Purges risk down to clean core games</i>\n\n"
            "⚡ <b>Upgrade Bettor's Markets (/edit):</b>\n"
            "Upgrades risky straight wins & Over 2.5 to verified live SportyBet safety markets (Double Chance, Over 1.5, Team Goals):\n"
            "• <code>/edit CODE 15 games 2 tickets</code> ➔ <i>Upgrades & extracts 2 Zero-Overlap Slips!</i>\n"
            "• <code>/edit CODE</code> ➔ <i>Upgrades slip to verified safe markets</i>\n\n"
            "📱 <b>Command Menu Modal:</b> Tap the <b>[Menu]</b> button at the bottom-left corner of your chat to view and run all commands with one tap!\n\n"
            "🛡️ <b>Strict Odds Floor:</b> Min odds ≥ <b>1.15x</b> strictly enforced across all picks."
        )

        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "⚙️ Daily Automation Hub", "callback_data": "auto:menu"},
                    {"text": "🚀 Dispatch Slips Now", "callback_data": "auto:dispatch"}
                ],
                [
                    {"text": "🎯 1.50x Rollover", "callback_data": "gen:odds:1.5:1"},
                    {"text": "⚡ 5x + 10x Duo (0-Overlap)", "callback_data": "gen:duo"}
                ],
                [
                    {"text": "🔥 5.0x (1 Slip)", "callback_data": "gen:odds:5.0:1"},
                    {"text": "🚀 10.0x Mega (1 Slip)", "callback_data": "gen:odds:10.0:1"}
                ],
                [
                    {"text": "🥅 10.0x Goal Kicks (Under 8.5)", "callback_data": "gen:goalkicks:10.0"},
                    {"text": "🥅 5.0x Goal Kicks (Under 8.5)", "callback_data": "gen:goalkicks:5.0"}
                ],
                [
                    {"text": "⚽ 10 Games (1 Slip)", "callback_data": "gen:games:10:1"},
                    {"text": "⚽ 10 Games (2 Slips · Zero Overlap)", "callback_data": "gen:games:10:2"}
                ]
            ]
        }
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_wizard_menu(self, chat_id: int | str, message_id: Optional[int] = None):
        """Step 1 of Tap-to-Build Wizard: Select Market Strategy."""
        msg = (
            "🎯 <b>StatIQ Interactive Ticket Wizard (Step 1/3)</b>\n\n"
            "Select your market strategy below:\n\n"
            "• <b>⚡ Hybrid Props:</b> Goal Kick Cushions + Over 1.5 Offsides (Smallest leg count)\n"
            "• <b>🎯 Mono-Option:</b> 100% Single Market (0.5 1H, Over 1.5, BTTS, Clean Sheets, etc.)\n"
            "• <b>🥅 Goal Kicks Only:</b> 1H Under 8.5/7.5 Cushions (High Odds: 1.40x–1.75x)\n"
            "• <b>🚩 Offsides Only:</b> Over 1.5 Bankers (96% leg strike rate)\n"
            "• <b>🎯 Pure Quant Odds:</b> Senior Top-Flight AI Accumulator\n"
            "• <b>⚽ By Match Count:</b> Top 10 or 15 Games (Single or 2-Slip Zero Overlap)\n"
            "• <b>🚀 1.50x VIP Rollover:</b> Daily Titanium Banker"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "⚡ 1. Hybrid Props (Recommended)", "callback_data": "wiz:m:hybrid"}
                ],
                [
                    {"text": "🎯 2. Mono-Option (Single Market)", "callback_data": "wiz:mono:pick"}
                ],
                [
                    {"text": "🥅 3. Goal Kicks Only", "callback_data": "wiz:m:gk"},
                    {"text": "🚩 4. Offsides Only", "callback_data": "wiz:m:offs"}
                ],
                [
                    {"text": "🎯 5. Target Odds Acca", "callback_data": "wiz:m:odds"},
                    {"text": "⚽ 6. By Match Count", "callback_data": "wiz:m:games"}
                ],
                [
                    {"text": "🚀 7. 1.50x Daily Rollover", "callback_data": "gen:odds:1.5:1"},
                    {"text": "« Back to Main Menu", "callback_data": "menu:main"}
                ]
            ]
        }
        if message_id:
            return self.edit_message_text(chat_id, message_id, msg, reply_markup=keyboard)
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_wizard_mono_picker(self, chat_id: int | str, message_id: Optional[int] = None):
        """Interactive Picker for Mono-Option (Single Market) Strategy."""
        msg = (
            "🎯 <b>StatIQ Mono-Option Picker (Single Market Mode)</b>\n\n"
            "Select an option below to build a dedicated slip with <b>100% matching market selections</b>:\n\n"
            "• <b>⚽ 0.5 1st Half:</b> Quick early goals in high-tempo games\n"
            "• <b>🎯 Over 1.5 Goals:</b> Highly consistent full-time goal lines\n"
            "• <b>🥅 BTTS (GG):</b> Both teams to score in high-xG encounters\n"
            "• <b>⚡ Under 3.5 Goals:</b> Defensive cushion / low scoring lines\n"
            "• <b>🚩 Offsides Over 1.5:</b> Tactical offside line bankers\n"
            "• <b>🧤 1H Goal Kicks:</b> Under 8.5/7.5 first half cushions\n"
            "• <b>🏆 Double Chance:</b> High-floor 1X / X2 stability\n\n"
            "<i>💡 You can also type any custom option directly in chat, e.g.:\n"
            "<code>/mono 3 goals in a row 10 odds</code> or <code>/mono clean sheet 5 odds</code></i>"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "⚽ 1. 0.5 1st Half Goals", "callback_data": "wiz:m:mono_0.5_1h"},
                    {"text": "🎯 2. Over 1.5 Goals FT", "callback_data": "wiz:m:mono_over_1.5"}
                ],
                [
                    {"text": "🥅 3. BTTS (Both Score)", "callback_data": "wiz:m:mono_btts_yes"},
                    {"text": "⚡ 4. Under 3.5 Goals", "callback_data": "wiz:m:mono_under_3.5"}
                ],
                [
                    {"text": "🚩 5. Offsides Over 1.5", "callback_data": "wiz:m:mono_offsides_1.5"},
                    {"text": "🧤 6. 1H Goal Kicks Under", "callback_data": "wiz:m:mono_goalkicks_1h"}
                ],
                [
                    {"text": "🏆 7. Double Chance (1X/X2)", "callback_data": "wiz:m:mono_double_chance"},
                    {"text": "« Back to Strategy Menu", "callback_data": "wiz:menu"}
                ]
            ]
        }
        if message_id:
            return self.edit_message_text(chat_id, message_id, msg, reply_markup=keyboard)
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_wizard_step2(self, chat_id: int | str, market: str, message_id: Optional[int] = None):
        """Step 2 of Tap-to-Build Wizard: Select Target Multiplier or Game Count."""
        names = {
            "hybrid": "⚡ Hybrid Props (Goal Kicks + Offsides)",
            "gk": "🥅 Goal Kicks (Under Cushions)",
            "offs": "🚩 Offsides (Over 1.5 Bankers)",
            "odds": "🎯 Quant Odds Accumulator",
            "games": "⚽ Match Count Accumulator"
        }
        if market.startswith("mono_"):
            slug = market.replace("mono_", "")
            from app.services.dynamic_market_engine import PRESET_MARKET_PROFILES, DynamicMarketEngine
            profile = PRESET_MARKET_PROFILES.get(slug) or DynamicMarketEngine.resolve_market_intent(slug)
            market_label = f"🎯 {profile.get('label', slug)}"
        else:
            market_label = names.get(market, "Selected Market")

        if market == "games":
            msg = (
                f"⚽ <b>StatIQ Ticket Wizard (Step 2/3)</b>\n\n"
                f"Market: <b>{market_label}</b>\n\n"
                f"Select your match count and variant configuration:"
            )
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "⚽ 10 Games (1 Slip)", "callback_data": "wiz:run:games:10:1:TODAY"},
                        {"text": "⚽ 10 Games (2 Slips · 0-Overlap)", "callback_data": "wiz:run:games:10:2:TODAY"}
                    ],
                    [
                        {"text": "⚽ 12 Games (2 Slips · 0-Overlap)", "callback_data": "wiz:run:games:12:2:TODAY"},
                        {"text": "⚽ 15 Games (1 Slip)", "callback_data": "wiz:run:games:15:1:TODAY"}
                    ],
                    [
                        {"text": "« Back to Markets", "callback_data": "wiz:menu"}
                    ]
                ]
            }
        else:
            msg = (
                f"🎯 <b>StatIQ Ticket Wizard (Step 2/3)</b>\n\n"
                f"Market: <b>{market_label}</b>\n\n"
                f"Select your target multiplier below:"
            )
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "🔥 3.0x Multiplier", "callback_data": f"wiz:t:{market}:3.0"},
                        {"text": "🔥 5.0x Multiplier", "callback_data": f"wiz:t:{market}:5.0"}
                    ],
                    [
                        {"text": "🚀 8.0x Multiplier", "callback_data": f"wiz:t:{market}:8.0"},
                        {"text": "🚀 10.0x Multiplier", "callback_data": f"wiz:t:{market}:10.0"}
                    ],
                    [
                        {"text": "💎 15.0x Multiplier", "callback_data": f"wiz:t:{market}:15.0"},
                        {"text": "💣 25.0x Mega Slip", "callback_data": f"wiz:t:{market}:25.0"}
                    ],
                    [
                        {"text": "« Back to Markets", "callback_data": "wiz:menu"}
                    ]
                ]
            }
        if message_id:
            return self.edit_message_text(chat_id, message_id, msg, reply_markup=keyboard)
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_wizard_step3(self, chat_id: int | str, market: str, odds: str, message_id: Optional[int] = None):
        """Step 3 of Tap-to-Build Wizard: Select Fixture Time Horizon."""
        names = {
            "hybrid": "⚡ Hybrid Props",
            "gk": "🥅 Goal Kicks",
            "offs": "🚩 Offsides",
            "odds": "🎯 Quant Odds"
        }
        if market.startswith("mono_"):
            slug = market.replace("mono_", "")
            from app.services.dynamic_market_engine import PRESET_MARKET_PROFILES, DynamicMarketEngine
            profile = PRESET_MARKET_PROFILES.get(slug) or DynamicMarketEngine.resolve_market_intent(slug)
            market_label = f"🎯 {profile.get('label', slug)}"
        else:
            market_label = names.get(market, "Props")
        msg = (
            f"📅 <b>StatIQ Ticket Wizard (Step 3/3)</b>\n\n"
            f"Market: <b>{market_label}</b> | Target: <b>{odds}x</b>\n\n"
            f"Select your fixture schedule horizon:\n"
            f"<i>(Multi-day slates let the bot cherry-pick the highest-tier fixtures)</i>"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "📅 1. Today Only", "callback_data": f"wiz:run:{market}:{odds}:TODAY"},
                    {"text": "⚡ 2. Today & Tomorrow (2-Day)", "callback_data": f"wiz:run:{market}:{odds}:TODAY_AND_TOMORROW"}
                ],
                [
                    {"text": "🔮 3. Tomorrow Only", "callback_data": f"wiz:run:{market}:{odds}:TOMORROW"},
                    {"text": "🔮 4. Tomorrow + Next Day", "callback_data": f"wiz:run:{market}:{odds}:TOMORROW_AND_NEXT"}
                ],
                [
                    {"text": "🌍 5. Weekend Block (Fri–Sun)", "callback_data": f"wiz:run:{market}:{odds}:WEEKEND"},
                    {"text": "🏆 6. Midweek UCL / European", "callback_data": f"wiz:run:{market}:{odds}:MIDWEEK_UCL"}
                ],
                [
                    {"text": f"« Back to Multiplier", "callback_data": f"wiz:m:{market}"}
                ]
            ]
        }
        if message_id:
            return self.edit_message_text(chat_id, message_id, msg, reply_markup=keyboard)
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def render_under_capacity_decision_card(
        self,
        chat_id: int | str,
        data: Dict[str, Any],
        message_id: Optional[int] = None
    ):
        """
        Universal Interactive Decision Gate:
        When available matches cannot reach the requested target odds or match count,
        reverts back to the user to choose:
        1. ✅ Book what's available for that day
        2. ⚡ Add tomorrow (expand horizon to reach full target)
        3. ❌ Cancel / Discard
        """
        market = data.get("market_type", "odds")
        target_odds = float(data.get("target_odds") or 10.0)
        avail_odds = float(data.get("available_odds") or 1.0)
        avail_count = int(data.get("available_count") or 0)
        horizon = data.get("time_horizon", "TODAY")
        prefer = data.get("prefer_line", "AUTO")
        target_games = data.get("target_games")

        market_names = {
            "gk": "🥅 Goal Kicks (Under Cushions)",
            "offs": "🚩 Offsides (Over 1.5 Bankers)",
            "hybrid": "⚡ Hybrid Props (Goal Kicks + Offsides)",
            "odds": "🎯 Quant Target Odds",
            "games": "⚽ Match Count Accumulator",
            "mono": f"🎯 {data.get('market_label', 'Single Market (Mono-Option)')}"
        }
        market_label = market_names.get(market, "Ticket Multiplier")
        _, _, _, horizon_desc = TimeHorizonService.get_horizon_bounds(horizon)

        if market == "games" and target_games:
            shortfall_text = (
                f"• <b>Requested Target:</b> {target_games} matches\n"
                f"• <b>Matches Available Today:</b> {avail_count} fixtures\n"
                f"• <b>Combined Odds:</b> {avail_odds:.2f}x\n\n"
                f"The board for <b>{horizon_desc}</b> only has <b>{avail_count}</b> matches meeting strict safety criteria, falling short of your <b>{target_games}</b> matches request."
            )
            book_btn_text = f"✅ Book What's Available ({avail_count} Games · {avail_odds:.2f}x)"
            expand_btn_text = f"⚡ Add Tomorrow (Expand to Reach {target_games} Games)"
        else:
            shortfall_text = (
                f"• <b>Requested Target:</b> {target_odds:.2f}x\n"
                f"• <b>Matches Available Today:</b> {avail_count} fixtures\n"
                f"• <b>Max Combined Multiplier:</b> {avail_odds:.2f}x\n\n"
                f"The board for <b>{horizon_desc}</b> only has <b>{avail_count}</b> matches meeting statistical cushions, giving <b>{avail_odds:.2f}x</b> (short of your <b>{target_odds:.2f}x</b> target)."
            )
            book_btn_text = f"✅ Book What's Available ({avail_odds:.2f}x)"
            expand_btn_text = f"⚡ Add Tomorrow (Expand to Reach {target_odds:.1f}x)"

        msg = (
            f"⚠️ <b>Board Capacity Shortfall</b>\n"
            f"Strategy: <b>{market_label}</b>\n\n"
            f"{shortfall_text}\n\n"
            f"👉 <b>How would you like to proceed?</b>"
        )

        keyboard = {
            "inline_keyboard": [
                [
                    {
                        "text": book_btn_text,
                        "callback_data": f"dec:book:{market}:{target_odds}:{avail_odds}:{horizon}:{prefer}"
                    }
                ],
                [
                    {
                        "text": expand_btn_text,
                        "callback_data": f"dec:expand:{market}:{target_odds}:{horizon}:{prefer}"
                    }
                ],
                [
                    {
                        "text": "❌ Cancel / Discard",
                        "callback_data": "dec:cancel"
                    }
                ]
            ]
        }

        if message_id:
            return self.edit_message_text(chat_id, message_id, msg, reply_markup=keyboard)
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_auto_command(self, chat_id: int | str, text: str = ""):
        """Displays Daily VIP Automation status with 1-tap toggles, or processes direct commands like /auto on, /auto off."""
        from app.services.rollover_cron_scheduler import rollover_scheduler

        t_clean = text.lower().strip()
        if " on" in t_clean or t_clean in ("/start_auto", "/autoon") or "enable" in t_clean:
            rollover_scheduler.save_config({"is_enabled": True})
            self.send_message(
                chat_id,
                "🟢 <b>Daily VIP Automation Activated!</b>\n\n"
                "The engine will automatically book and dispatch 1.50x Rollover, 5.0x Precision, and 10.0x Mega slips daily at <b>10:00 AM WAT</b>.\n"
                "Adaptive Calendar Engine is active (Weekend Strict Zero-Overlap | Weekday Smart Hybrid)."
            )
        elif " off" in t_clean or t_clean in ("/stop_auto", "/autooff") or "disable" in t_clean or "pause" in t_clean:
            rollover_scheduler.save_config({"is_enabled": False})
            self.send_message(
                chat_id,
                "⏸️ <b>Daily VIP Automation Paused.</b>\n\n"
                "Scheduled 10:00 AM WAT dispatches are paused. Send <code>/auto on</code> to resume at any time."
            )

        cfg = rollover_scheduler.get_config()

        master_on = cfg.get("is_enabled", True)
        ro_on = cfg.get("enable_rollover_2x", True)
        acca5_on = cfg.get("enable_acca_5x", True)
        acca10_on = cfg.get("enable_acca_10x", True)
        acca20_on = cfg.get("enable_acca_20x", False)
        disp_time = cfg.get("dispatch_time", "10:00")
        active_days = cfg.get("active_days", ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"])

        ro_odds = float(cfg.get("rollover_target_odds") or cfg.get("target_odds") or 1.50)
        a5_odds = float(cfg.get("acca_5x_target_odds") or 5.00)
        a10_odds = float(cfg.get("acca_10x_target_odds") or 10.00)
        a20_odds = float(cfg.get("acca_20x_target_odds") or 20.00)

        active_days_set = set(d.upper() for d in active_days)
        if active_days_set >= {"MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"}:
            days_label = "Daily (Mon–Sun)"
        elif active_days_set == {"MON", "TUE", "WED", "THU", "FRI"}:
            days_label = "Weekdays (Mon–Fri)"
        elif active_days_set == {"SAT", "SUN"}:
            days_label = "Weekends (Sat–Sun)"
        else:
            days_label = ", ".join(active_days)

        ro_icon = "✅ ON" if ro_on else "❌ OFF"
        acca5_icon = "✅ ON" if acca5_on else "❌ OFF"
        acca10_icon = "✅ ON" if acca10_on else "❌ OFF"
        acca20_icon = "✅ ON" if acca20_on else "❌ OFF"
        master_icon = "🟢 ACTIVE" if master_on else "⏸️ PAUSED"

        msg = (
            "⚙️ <b>StatIQ Daily VIP Automation Controller</b>\n\n"
            f"🤖 <b>Scheduler Status:</b> {master_icon}\n"
            f"⏰ <b>Dispatch Time:</b> <b>{disp_time} AM WAT</b>\n"
            f"📅 <b>Active Days:</b> <b>{days_label}</b>\n"
            "🔒 <b>Zero-Overlap Guarantee:</b> 100% Unique Fixtures Across All Daily Slips\n\n"
            "<b>📅 Daily VIP Slips (100% Zero-Overlap):</b>\n"
            f"• 🎯 <b>{ro_odds:.2f}x Rollover:</b> {ro_icon} (3 Banker Legs, 100% Isolated)\n"
            f"• ⚡ <b>{a5_odds:.1f}x Precision:</b> {acca5_icon} (High-Assurance Cushions)\n"
            f"• 🚀 <b>{a10_odds:.1f}x Mega:</b> {acca10_icon} (Zero-Overlap Multiplier)\n"
            f"• ⚡ <b>{a20_odds:.1f}x Monster:</b> {acca20_icon} (Max Dominance Accumulator)\n\n"
            "<i>Tap any button below to toggle tickets on/off, cycle active days, or dispatch today's slips instantly:</i>"
        )

        keyboard = {
            "inline_keyboard": [
                [
                    {"text": f"🎯 {ro_odds:.2f}x Rollover ({'ON' if ro_on else 'OFF'})", "callback_data": "auto:toggle:ro"},
                    {"text": f"⚡ {a5_odds:.1f}x Precision ({'ON' if acca5_on else 'OFF'})", "callback_data": "auto:toggle:5x"}
                ],
                [
                    {"text": f"🚀 {a10_odds:.1f}x Mega ({'ON' if acca10_on else 'OFF'})", "callback_data": "auto:toggle:10x"},
                    {"text": f"⚡ {a20_odds:.1f}x Monster ({'ON' if acca20_on else 'OFF'})", "callback_data": "auto:toggle:20x"}
                ],
                [
                    {"text": f"🤖 Master ({'Active' if master_on else 'Paused'})", "callback_data": "auto:toggle:master"},
                    {"text": f"📅 Days: {days_label}", "callback_data": "auto:cycle:days"}
                ],
                [
                    {"text": "🚀 Dispatch Today's Slips Now", "callback_data": "auto:dispatch"}
                ]
            ]
        }
        return self.send_message(chat_id, msg, reply_markup=keyboard)

    def handle_schedule_command(self, chat_id: int | str, command_text: str):
        """Allows configuring dispatch time and active days via /schedule command."""
        from app.services.rollover_cron_scheduler import rollover_scheduler
        cfg = rollover_scheduler.get_config()
        t_lower = command_text.lower().strip()

        updates = {}
        # Check for time pattern (e.g. 10:00, 09:30)
        time_match = re.search(r"\b(\d{1,2}:\d{2})\b", t_lower)
        if time_match:
            raw_time = time_match.group(1)
            parts = raw_time.split(":")
            formatted_time = f"{int(parts[0]):02d}:{parts[1]}"
            updates["dispatch_time"] = formatted_time

        # Check for days pattern
        if "daily" in t_lower or "all" in t_lower or "everyday" in t_lower:
            updates["active_days"] = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
        elif "weekday" in t_lower or "weekdays" in t_lower or "mon-fri" in t_lower:
            updates["active_days"] = ["MON", "TUE", "WED", "THU", "FRI"]
        elif "weekend" in t_lower or "weekends" in t_lower or "sat-sun" in t_lower:
            updates["active_days"] = ["SAT", "SUN"]

        if updates:
            rollover_scheduler.save_config(updates)
            self.send_message(
                chat_id,
                f"✅ <b>Automation Schedule Updated!</b>\n"
                f"⏰ <b>Dispatch Time:</b> {updates.get('dispatch_time', cfg.get('dispatch_time', '10:00'))} AM WAT\n"
                f"📅 <b>Active Days:</b> {', '.join(updates.get('active_days', cfg.get('active_days', [])))}\n"
            )
        self.handle_auto_command(chat_id)

    def handle_challenge_command(self, chat_id: int | str):
        """Displays Compounding Challenge ladder status with current day, stake, and picks."""
        from app.services.rollover_cron_scheduler import rollover_scheduler
        camp = rollover_scheduler.get_active_campaign()

        if camp.get("has_active") is False or camp.get("challenge_status") in ("DISMISSED", "REMOVED"):
            msg = (
                "🏆 <b>StatIQ Compounding Challenge Ladder</b>\n\n"
                "There is currently no active compounding challenge running.\n\n"
                "Tap below to kick off a fresh compounding run with automated daily 1.50x compounding stakes:"
            )
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "🚀 Start 3-Day Challenge (₦5k ➔ ₦17k)", "callback_data": "camp:start:3"}
                    ],
                    [
                        {"text": "🔥 Start 5-Day Challenge (₦5k ➔ ₦38k)", "callback_data": "camp:start:5"}
                    ],
                    [
                        {"text": "🎯 Generate 1.50x Rollover Slip Now", "callback_data": "gen:rollover"}
                    ]
                ]
            }
            return self.send_message(chat_id, msg, reply_markup=keyboard)

        curr_day = camp.get("current_day", 1)
        tot_days = camp.get("total_days", 3)
        curr_stake = camp.get("current_stake", 5000)
        target_odds = camp.get("target_odds", 1.50)
        pot_win = round(curr_stake * target_odds)
        won_cnt = camp.get("won_count", 0)
        final_goal = camp.get("final_goal", round(camp.get("starting_stake", 5000) * (target_odds ** tot_days)))
        
        lines = [
            f"🏆 <b>StatIQ {tot_days}-Day Compounding Challenge</b>",
            f"📅 <b>Progress:</b> Day <b>{curr_day} of {tot_days}</b> ({won_cnt}/{tot_days} Days Won)",
            f"💰 <b>Current Day Stake:</b> ₦{curr_stake:,.0f} ➔ Target: <b>₦{pot_win:,.0f}</b>",
            f"🎯 <b>Final Campaign Goal:</b> <b>₦{final_goal:,.0f}</b>",
            ""
        ]
        
        for d in camp.get("days", []):
            d_num = d.get("day")
            d_stk = d.get("stake")
            d_payout = d.get("potential_payout")
            status = d.get("status")
            wday = d.get("weekday")
            if status == "WON":
                icon = "✅ WON"
            elif status == "LOST":
                icon = "❌ LOST"
            elif status == "RUNNING":
                icon = "⏳ IN PLAY (TODAY)"
            else:
                icon = "⚪ PENDING"
            lines.append(f"• <b>Day {d_num} ({wday}):</b> {icon} — ₦{d_stk:,.0f} ➔ ₦{d_payout:,.0f}")
            
        active_t = camp.get("active_ticket")
        if active_t and active_t.get("booking_code"):
            code = active_t.get("booking_code")
            act_odds = active_t.get("actual_odds") or target_odds
            lines.append("")
            lines.append(f"🎟️ <b>Today's Day {curr_day} SportyBet Code:</b> <code>{code}</code> (@ <b>{act_odds:.2f}x</b>)")
            lines.append(f"🔗 <a href=\"https://www.sportybet.com/ng/?shareCode={code}\"><b>Open Directly in SportyBet</b></a>")

        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "🚀 Dispatch Slips Now", "callback_data": "auto:dispatch"},
                    {"text": f"✅ Mark Day {curr_day} Won", "callback_data": f"camp:won:{curr_day}"}
                ],
                [
                    {"text": "🔄 Start Fresh 3-Day Challenge", "callback_data": "camp:start:3"},
                    {"text": "🗑️ Conclude / Remove Campaign", "callback_data": "camp:dismiss"}
                ]
            ]
        }
        return self.send_message(chat_id, "\n".join(lines), reply_markup=keyboard)

    def handle_dispatch_command(self, chat_id: int | str):
        """Immediately executes and delivers the Daily VIP Trio tickets to Telegram."""
        now_ts = time.time()
        last_ts = getattr(self, "_last_dispatch_ts", 0)
        if (now_ts - last_ts) < 30:
            self.send_message(chat_id, "⏳ <b>Dispatch in progress or completed recently.</b> Please allow 30s between runs.")
            return
        self._last_dispatch_ts = now_ts

        self.send_message(
            chat_id,
            "⏳ <b>StatIQ Daily VIP Automation:</b> Querying today's fixtures and generating <b>1.50x Rollover, 5.0x Precision, and 10.0x Mega slips</b> with <b>Strict Zero-Overlap</b>..."
        )

        try:
            from app.services.rollover_cron_scheduler import rollover_scheduler
            from app.services.rollover_telegram_notifier import RolloverTelegramNotifier

            creds = RolloverTelegramNotifier.get_credentials()
            vip_chat_id = str(creds.get("chat_id") or "")
            is_same_channel = (str(chat_id) == vip_chat_id)

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                trio_res = loop.run_until_complete(
                    rollover_scheduler.run_now()
                )
            finally:
                loop.close()

            status = trio_res.get("status")
            if status != "SUCCESS":
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {trio_res.get('message', 'Could not assemble tickets.')}")
                return

            dispatched_count = 0

            # If this command was run outside the VIP main channel, also forward the slips to the requester's chat
            if not is_same_channel:
                # 1. Rollover slip
                ro_ticket = trio_res.get("rollover_ticket")
                if ro_ticket and ro_ticket.get("picks"):
                    ro_target = ro_ticket.get("target_odds", 1.50)
                    self._dispatch_ticket_message(
                        chat_id=chat_id,
                        title=ro_ticket.get("title") or f"🎯 StatIQ {ro_target:.2f}x Elite Rollover Slip",
                        booking_code=ro_ticket.get("booking_code"),
                        share_url=ro_ticket.get("share_url"),
                        total_odds=ro_ticket.get("actual_odds", ro_target),
                        confidence=ro_ticket.get("confidence_score", 90.0),
                        picks=ro_ticket.get("picks", []),
                        extra_note=f"Daily VIP Slip 1 · 🎯 {ro_target:.2f}x Rollover ({len(ro_ticket.get('picks', []))} Banker Legs · 100% Isolated) · Min Odds ≥ 1.15x"
                    )
                    dispatched_count += 1

                # 2. Precision Multiplier
                acca5 = trio_res.get("acca_5x_ticket")
                if acca5 and acca5.get("picks"):
                    a5_target = acca5.get("target_odds", 5.0)
                    self._dispatch_ticket_message(
                        chat_id=chat_id,
                        title=acca5.get("title") or f"🎯 StatIQ {a5_target:.1f}x Precision Multiplier Slip",
                        booking_code=acca5.get("booking_code"),
                        share_url=acca5.get("share_url"),
                        total_odds=acca5.get("actual_odds", a5_target),
                        confidence=acca5.get("confidence_score", 65.0),
                        picks=acca5.get("picks", []),
                        extra_note=f"Daily VIP Slip 2 · 🎯 {a5_target:.1f}x Precision Acca (High-Assurance Cushions) · Min Odds ≥ 1.15x"
                    )
                    dispatched_count += 1

                # 3. Mega Multiplier
                acca10 = trio_res.get("acca_10x_ticket")
                if acca10 and acca10.get("picks"):
                    a10_target = acca10.get("target_odds", 10.0)
                    self._dispatch_ticket_message(
                        chat_id=chat_id,
                        title=acca10.get("title") or f"⚡ StatIQ {a10_target:.1f}x Mega Multiplier Slip",
                        booking_code=acca10.get("booking_code"),
                        share_url=acca10.get("share_url"),
                        total_odds=acca10.get("actual_odds", a10_target),
                        confidence=acca10.get("confidence_score", 52.0),
                        picks=acca10.get("picks", []),
                        extra_note=f"Daily VIP Slip 3 · ⚡ {a10_target:.1f}x Mega Multiplier · 🔒 Zero-Overlap · Min Odds ≥ 1.15x"
                    )
                    dispatched_count += 1

                # 4. Monster Multiplier (if present)
                acca20 = trio_res.get("acca_20x_ticket")
                if acca20 and acca20.get("picks"):
                    a20_target = acca20.get("target_odds", 20.0)
                    self._dispatch_ticket_message(
                        chat_id=chat_id,
                        title=acca20.get("title") or f"🚀 StatIQ {a20_target:.1f}x Monster Acca Slip",
                        booking_code=acca20.get("booking_code"),
                        share_url=acca20.get("share_url"),
                        total_odds=acca20.get("actual_odds", a20_target),
                        confidence=acca20.get("confidence_score", 35.0),
                        picks=acca20.get("picks", []),
                        extra_note=f"Daily VIP Slip 4 · 🚀 {a20_target:.1f}x Monster Acca · 🔒 Zero-Overlap · Min Odds ≥ 1.15x"
                    )
                    dispatched_count += 1
            else:
                # In VIP channel, RolloverTelegramNotifier already delivered all slips directly
                dispatched_count = (
                    (1 if trio_res.get("rollover_ticket") else 0) +
                    (1 if trio_res.get("acca_5x_ticket") else 0) +
                    (1 if trio_res.get("acca_10x_ticket") else 0) +
                    (1 if trio_res.get("acca_20x_ticket") else 0)
                )

            if dispatched_count > 0:
                cal_mode = "Daily VIP Banker Suite"
                self.send_message(
                    chat_id,
                    f"✅ <b>Daily VIP Automation Complete!</b> Dispatched {dispatched_count} slips via <b>{cal_mode}</b> with <b>{trio_res.get('total_unique_fixtures', 0)} unique fixtures</b>."
                )
        except Exception as e:
            logger.error(f"[TelegramBot] Dispatch error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Dispatch failed ({_esc(str(e))}).")

    def handle_first_half_command(self, chat_id: int | str, text: str):
        """
        On-demand 1st Half Over 0.5 Goals Scanner (SportyBet Market 68) — command-only, no extra buttons.
        Examples:
          /1h                -> 5x odds
          /1h 10             -> 10x odds
          /1h 50             -> 50x odds
          /1h 15g            -> 15 games (or '/1h 15 games')
          /1h 5 10 50        -> Zero-Overlap 3 slips (5x, 10x, 50x)
          /1h trio           -> Zero-Overlap 3 slips (5x, 10x, 50x)
          Modifiers: eng, weekend, 24h, 7d
        """
        self.send_chat_action(chat_id, "typing")
        low = (text or "").strip().lower()
        args_str = low.split(" ", 1)[1] if " " in low else ""
        english_only = any(k in args_str for k in ["eng", "england", "uk"])
        date_window = "WEEKEND" if "weekend" in args_str else ("NEXT_24H" if "24h" in args_str else ("NEXT_7D" if "7d" in args_str else "TODAY"))

        # Check for games mode (e.g., '/1h 15g' or '/1h 15 games')
        games_match = re.search(r"\b(\d+)\s*(?:g|games|game|legs|leg)\b", args_str)
        # Extract standalone numbers (excluding 24 in 24h and 7 in 7d)
        cleaned_args = re.sub(r"\b(?:24h|7d)\b", "", args_str)
        nums = [float(n) for n in re.findall(r"\b(\d+\.?\d*)\b", cleaned_args)]

        is_trio = ("trio" in args_str) or (len(nums) >= 2 and not games_match)

        try:
            from app.services.first_half_builder import FirstHalfOver05Builder

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            if is_trio:
                targets = nums[:4] if len(nums) >= 2 else [5.0, 10.0, 50.0]
                t_label = " / ".join(f"{int(x) if x == int(x) else x}x" for x in targets)
                self.send_message(
                    chat_id,
                    f"🔥 <b>StatIQ 1H Over 0.5 Zero-Overlap Portfolio ({t_label}):</b> "
                    f"Scanning live SportyBet Market 68 odds ({date_window}{' · England Only' if english_only else ''})..."
                )
                try:
                    res = loop.run_until_complete(
                        FirstHalfOver05Builder.build_portfolio(
                            targets=targets,
                            date_window=date_window,
                            english_only=english_only,
                            reshuffle_seed=int(time.time()),
                        )
                    )
                finally:
                    loop.close()

                if not res or res.get("status") != "SUCCESS" or not res.get("portfolio_tickets"):
                    msg = res.get("message") if isinstance(res, dict) else "No qualifying 1H Over 0.5 fixtures found."
                    self.send_message(chat_id, f"⚠️ <b>1H Over 0.5 Scanner:</b> {_esc(msg)}")
                    return

                for t in res["portfolio_tickets"]:
                    legs = t.get("approved_legs", [])
                    if not legs:
                        continue
                    lines = [
                        f"🔥 <b>{_esc(t.get('title') or '1H Over 0.5 Slip')}</b> (Zero Overlap)",
                        f"📊 <b>Total Odds:</b> <code>{t.get('accumulated_odds', 0):.2f}x</code> | <b>Legs:</b> {len(legs)}",
                    ]
                    if t.get("booking_code"):
                        lines.append(f"🎫 <b>SportyBet Code:</b> <code>{_esc(t['booking_code'])}</code>")
                    if t.get("share_url"):
                        lines.append(f"🔗 <a href=\"{_esc(t['share_url'])}\">Load on SportyBet</a>")
                    lines.append("")
                    for idx, leg in enumerate(legs, 1):
                        h = _esc(leg.get("home_team", "Home"))
                        a = _esc(leg.get("away_team", "Away"))
                        comp = _esc(leg.get("competition", ""))
                        odd = float(leg.get("odds") or leg.get("estimated_odds") or 0.0)
                        lines.append(f"{idx}. <b>{h} v {a}</b> ({comp}) — 1H O0.5 @ <b>{odd:.2f}</b>")
                    self.send_message(chat_id, "\n".join(lines))
                return

            # Single-ticket mode (by games OR by target odds)
            preset = "CUSTOM"
            target_mode = "ODDS"
            target_odds = 5.0
            target_games = None

            if games_match:
                target_mode = "GAMES"
                target_games = max(1, min(18, int(games_match.group(1))))
                target_odds = None
                req_desc = f"{target_games} games"
            elif nums:
                target_odds = max(1.5, nums[0])
                req_desc = f"{int(target_odds) if target_odds == int(target_odds) else target_odds}x odds"
            else:
                preset = "SAFE_5"
                target_odds = 5.0
                req_desc = "5x odds"

            self.send_message(
                chat_id,
                f"🔥 <b>StatIQ 1H Over 0.5 Scanner ({req_desc}):</b> Scanning live SportyBet Market 68 odds "
                f"({date_window}{' · England Only' if english_only else ''})..."
            )

            try:
                res = loop.run_until_complete(
                    FirstHalfOver05Builder.build_ticket(
                        preset=preset,
                        target_mode=target_mode,
                        target_odds=target_odds,
                        target_games=target_games,
                        date_window=date_window,
                        english_only=english_only,
                        reshuffle_seed=int(time.time()),
                    )
                )
            finally:
                loop.close()

            if not res or res.get("status") != "SUCCESS" or not res.get("ticket", {}).get("approved_legs"):
                msg = res.get("message") if isinstance(res, dict) else "No qualifying 1H Over 0.5 fixtures found."
                self.send_message(chat_id, f"⚠️ <b>1H Over 0.5 Scanner:</b> {_esc(msg)}")
                return

            t = res["ticket"]
            legs = t.get("approved_legs", [])
            lines = [
                f"🔥 <b>1H Over 0.5 · {req_desc.upper()} ({len(legs)} Legs)</b>",
                f"📊 <b>Total Odds:</b> <code>{t.get('accumulated_odds', 0):.2f}x</code> | <b>Legs:</b> {len(legs)}",
            ]
            if t.get("booking_code"):
                lines.append(f"🎫 <b>SportyBet Code:</b> <code>{_esc(t['booking_code'])}</code>")
            if t.get("share_url"):
                lines.append(f"🔗 <a href=\"{_esc(t['share_url'])}\">Load on SportyBet</a>")
            lines.append("")

            for idx, leg in enumerate(legs, 1):
                h = _esc(leg.get("home_team", "Home"))
                a = _esc(leg.get("away_team", "Away"))
                comp = _esc(leg.get("competition", ""))
                odd = float(leg.get("odds") or leg.get("estimated_odds") or 0.0)
                mp = int(round(float(leg.get("model_probability") or 0.0) * 100))
                lines.append(f"{idx}. <b>{h} v {a}</b> ({comp}) — 1H O0.5 @ <b>{odd:.2f}</b> ({mp}%)")

            lines.append("\n💡 <i>Commands: /1h 5 · /1h 10 · /1h 50 · /1h 15g · /1h 5 10 50 (zero-overlap)</i>")
            self.send_message(chat_id, "\n".join(lines))
        except Exception as e:
            logger.error(f"[TelegramBot] /1h error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>1H Over 0.5 Scanner Error:</b> {_esc(str(e))}")

    def handle_rollover_command(self, chat_id: int | str):
        """Generates and delivers today's Elite Rollover ticket on demand (1.50x - 1.65x across 2-3 banker games)."""
        self.send_chat_action(chat_id, "typing")
        self.send_message(chat_id, "⏳ <b>StatIQ Elite Rollover Engine:</b> Querying today's fixtures and calculating low-variance Poisson probabilities (1.50x Target)...")

        try:
            from app.services.elite_rollover_engine import EliteRolloverEngine

            # Run rollover generation asynchronously
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                res = loop.run_until_complete(
                    EliteRolloverEngine.book_and_dispatch_rollover(
                        target_odds=1.50,
                        send_telegram=False,
                        max_leg_odds=1.45
                    )
                )
            finally:
                loop.close()

            status = res.get("status")
            if status == "SUCCESS":
                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title="🎯 StatIQ Elite Rollover Slip",
                    booking_code=res.get("booking_code"),
                    share_url=res.get("share_url"),
                    total_odds=res.get("actual_odds", 1.50),
                    confidence=res.get("confidence_score", 90.0),
                    picks=res.get("picks", []),
                    extra_note="Automated via StatIQ Telegram Controller · 2–3 Banker Matches · Min Odds ≥ 1.15x"
                )
            else:
                msg = f"⚠️ <b>Rollover Notice:</b> {res.get('message', 'Unable to build rollover slip at this moment.')}"
                self.send_message(chat_id, msg)
        except Exception as e:
            logger.error(f"[TelegramBot] Rollover error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Rollover engine failed ({_esc(str(e))}). Please try again.")

    def handle_odds_command(
        self,
        chat_id: int | str,
        target_odds: float,
        num_tickets: int = 1,
        time_horizon: str = "TODAY",
        allow_lower_leagues: bool = False,
        allow_partial: bool = False
    ):
        """Generates an AI accumulator targeting a specific odds multiplier (1 or more slips)."""
        num_tickets = max(1, min(4, int(num_tickets or 1)))
        self.send_chat_action(chat_id, "typing")
        variant_desc = f"<b>{num_tickets} Zero-Overlap Variant Slips</b>" if num_tickets > 1 else "1 core slip"
        horizon_desc = " (Weekend Horizon)" if time_horizon == "WEEKEND" else (" (Midweek UCL/European Cups)" if time_horizon == "MIDWEEK_UCL" else "")
        self.send_message(
            chat_id,
            f"⏳ <b>StatIQ Elite Selection Engine:</b> Building {variant_desc} targeting <b>{target_odds:.2f}x</b> odds{horizon_desc} (Min Odds ≥ 1.15x)..."
        )

        try:
            from app.services.elite_rollover_engine import EliteRolloverEngine

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                portfolio = loop.run_until_complete(
                    EliteRolloverEngine.generate_elite_accumulator(
                        target_odds=target_odds,
                        num_tickets=num_tickets,
                        time_horizon=time_horizon,
                        allow_lower_leagues=allow_lower_leagues
                    )
                )
            finally:
                loop.close()

            # Fallback to ticket builder if elite accumulator returned empty (only if TODAY and allow_lower_leagues)
            if not portfolio and time_horizon == "TODAY" and allow_lower_leagues:
                from app.api.endpoints.ticket_builder import BuildTicketRequest, build_ai_ticket
                req = BuildTicketRequest(
                    target_odds=target_odds,
                    target_mode="ODDS",
                    mode="ACCUMULATOR",
                    num_tickets=num_tickets,
                    overlap_mode="ZERO_OVERLAP",
                    use_live_odds=True,
                    risk_profile="BALANCED"
                )
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    res = loop.run_until_complete(build_ai_ticket(req))
                    portfolio = res.get("portfolio_tickets") or ([res.get("ticket")] if res.get("ticket") else [])
                finally:
                    loop.close()

            # Decision Gate: If available senior top-flight matches fall short of target and allow_partial is False
            if not allow_partial and portfolio and not allow_lower_leagues:
                first_slip = portfolio[0]
                acc_odds = float(first_slip.get("accumulated_odds") or 1.0)
                approved_legs = first_slip.get("approved_legs") or []
                if acc_odds < (target_odds * 0.85):
                    self.render_under_capacity_decision_card(chat_id, {
                        "market_type": "odds",
                        "target_odds": target_odds,
                        "available_odds": acc_odds,
                        "available_count": len(approved_legs),
                        "time_horizon": time_horizon
                    })
                    return

            dispatched = 0
            best_odds = 0.0
            for slip in portfolio:
                slip_idx = slip.get("ticket_index", dispatched + 1)
                approved_legs = slip.get("approved_legs") or []
                if not approved_legs:
                    continue

                booking_code = slip.get("booking_code")
                share_url = slip.get("share_url")
                acc_odds = slip.get("accumulated_odds") or target_odds
                best_odds = max(best_odds, float(acc_odds))
                comb_prob = (slip.get("combined_probability") or 0.65) * 100.0

                tier_note = "Vetted Mid-Tier Leagues Included (AI Poisson Modeled)" if allow_lower_leagues else "Senior Top-Flight Only"
                title = (
                    f"🎯 StatIQ Elite Multiplier — Slip #{slip_idx} of {len(portfolio)} ({len(approved_legs)} Legs)"
                    if len(portfolio) > 1
                    else f"🎯 StatIQ Elite Multiplier ({len(approved_legs)} Legs)"
                )
                extra_note = (
                    f"Target: {target_odds:.2f}x · 🔒 Zero-Overlap Guarantee (100% Unique Fixtures) · Min Odds ≥ 1.15x · {tier_note}"
                    if len(portfolio) > 1
                    else f"Target: {target_odds:.2f}x · {tier_note} · Min Odds ≥ 1.15x"
                )

                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title=title,
                    booking_code=booking_code,
                    share_url=share_url,
                    total_odds=acc_odds,
                    confidence=comb_prob,
                    picks=approved_legs,
                    extra_note=extra_note
                )
                dispatched += 1

            if dispatched > 0 and best_odds < (target_odds * 0.85) and not allow_lower_leagues:
                # Two-tier waterfall opt-in button
                markup = {
                    "inline_keyboard": [
                        [
                            {
                                "text": f"🎯 Hit Full {target_odds:.0f}x Target (Include Vetted Mid-Tier Leagues)",
                                "callback_data": f"expand_lower:{target_odds:.1f}:{time_horizon}"
                            }
                        ]
                    ]
                }
                self.send_message(
                    chat_id,
                    f"💡 <b>Senior Top-Flight Board Notice:</b>\n"
                    f"Today's pure senior top-flight matches safely reached <b>{best_odds:.2f}x</b>.\n\n"
                    f"🎯 <b>Want the full {target_odds:.0f}x target?</b>\n"
                    f"You can expand the selection to include competitive <b>vetted mid-tier leagues</b> (e.g. Championship, 2. Bundesliga, Eerste Divisie, Segunda Division).\n\n"
                    f"🛡️ <i>StatIQ's AI prediction engine still strictly applies Poisson goal-expectancy models, H2H dominance, and safety cushions to ensure maximum prediction accuracy on these matches. (Under-21s, youth, and low-tier divisions remain 100% excluded).</i>",
                    reply_markup=markup
                )
            elif dispatched == 0:
                if not allow_lower_leagues:
                    markup = {
                        "inline_keyboard": [
                            [
                                {
                                    "text": f"🎯 Build {target_odds:.0f}x Target (Include Vetted Mid-Tier Leagues)",
                                    "callback_data": f"expand_lower:{target_odds:.1f}:{time_horizon}"
                                }
                            ]
                        ]
                    }
                    self.send_message(
                        chat_id,
                        f"⚠️ <b>Senior Top-Flight Board Notice:</b>\n"
                        f"Senior top-flight leagues alone do not have enough qualifying banker games to reach <b>{target_odds:.2f}x</b> right now without compromising our strict safety floor.\n\n"
                        f"⚡ <b>Option:</b> Tap below to expand with competitive <b>vetted mid-tier leagues</b> (e.g. Championship, 2. Bundesliga, Eerste Divisie, Segunda Division).\n\n"
                        f"🛡️ <i>Our AI prediction engine applies the exact same Poisson probability modeling, H2H dominance, and statistical safety cushions so every pick meets our high win-rate standards. (Under-21s, youth, and low-tier divisions remain strictly excluded).</i>",
                        reply_markup=markup
                    )
                else:
                    self.send_message(
                        chat_id,
                        f"⚠️ <b>Notice:</b> Even with vetted mid-tier leagues included, there are currently not enough qualifying fixtures meeting StatIQ's strict win probability and safety criteria for a <b>{target_odds:.2f}x</b> accumulator right now.\n\n"
                        f"💡 <i>Tip: Try targeting lower odds (e.g. <code>/odds 1.5</code> or <code>/odds 5</code>) or check back closer to kickoff when more betting markets open!</i>"
                    )
        except Exception as e:
            logger.error(f"[TelegramBot] Odds build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate ticket ({_esc(str(e))}).")

    def handle_duo_command(self, chat_id: int | str, targets: Optional[List[float]] = None):
        """
        Generates simultaneous 5.0x Precision Multiplier + 10.0x Mega Multiplier slips
        with STRICT ZERO-OVERLAP (100% unique fixtures across both slips).
        Uses the exact same Elite Vetted Selection Engine as the 10:00 AM daily automation.
        """
        targets = targets or [5.0, 10.0]
        self.send_chat_action(chat_id, "typing")
        if len(targets) > 1 and all(abs(t - targets[0]) < 0.01 for t in targets):
            targets_str = f"{len(targets)}x {targets[0]:.1f}x"
        else:
            targets_str = " + ".join(f"{t:.1f}x" for t in targets)
        self.send_message(
            chat_id,
            f"⏳ <b>StatIQ Elite Multi-Multiplier Engine:</b> Generating simultaneous <b>{targets_str}</b> slips (Strict Zero-Overlap Guarantee · Min Odds ≥ 1.15x)..."
        )

        try:
            from app.services.elite_rollover_engine import EliteRolloverEngine

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                portfolio = loop.run_until_complete(
                    EliteRolloverEngine.generate_elite_multi_target_portfolio(targets=targets)
                )
            finally:
                loop.close()

            if not portfolio:
                self.send_message(
                    chat_id,
                    "⚠️ Could not assemble multi-target slips with current live board fixtures. Please try again shortly."
                )
                return

            dispatched = 0
            for slip in portfolio:
                approved_legs = slip.get("approved_legs") or []
                if not approved_legs:
                    continue

                booking_code = slip.get("booking_code")
                share_url = slip.get("share_url")
                acc_odds = slip.get("accumulated_odds") or 5.0
                comb_prob = (slip.get("combined_probability") or 0.65) * 100.0
                title = slip.get("title") or f"🎯 StatIQ Slip #{dispatched + 1}"

                extra_note = "🔒 Strict Zero-Overlap Guarantee (Zero matches shared with other slips) · Min Odds ≥ 1.15x"
                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title=f"{title} ({len(approved_legs)} Legs)",
                    booking_code=booking_code,
                    share_url=share_url,
                    total_odds=acc_odds,
                    confidence=comb_prob,
                    picks=approved_legs,
                    extra_note=extra_note
                )
                dispatched += 1

            if dispatched == 0:
                self.send_message(chat_id, "⚠️ <b>Notice:</b> No suitable elite fixtures available meeting safety & odds floor right now.")
        except Exception as e:
            logger.error(f"[TelegramBot] Dual odds build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate dual tickets ({_esc(str(e))}).")

    def handle_games_command(
        self,
        chat_id: int | str,
        target_games: int,
        num_tickets: int = 1,
        time_horizon: str = "TODAY",
        allow_partial: bool = False
    ):
        """Generates an AI accumulator with an exact game count (1 or more slips)."""
        target_games = max(3, min(35, target_games))
        num_tickets = max(1, min(4, int(num_tickets or 1)))
        self.send_chat_action(chat_id, "typing")
        variant_desc = f"<b>{num_tickets} Zero-Overlap Slips</b> of {target_games} matches each" if num_tickets > 1 else f"top <b>{target_games}</b> matches"
        self.send_message(
            chat_id,
            f"⏳ <b>StatIQ Elite Selection Engine:</b> Selecting {variant_desc} (Min Odds ≥ 1.15x)..."
        )

        try:
            from app.services.elite_rollover_engine import EliteRolloverEngine

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                portfolio = loop.run_until_complete(
                    EliteRolloverEngine.generate_elite_accumulator(
                        target_games=target_games,
                        num_tickets=num_tickets
                    )
                )
            finally:
                loop.close()

            # Fallback to ticket builder if elite accumulator returned empty
            if not portfolio:
                from app.api.endpoints.ticket_builder import BuildTicketRequest, build_ai_ticket
                req = BuildTicketRequest(
                    target_games=target_games,
                    target_mode="GAMES",
                    mode="ACCUMULATOR",
                    num_tickets=num_tickets,
                    overlap_mode="ZERO_OVERLAP",
                    use_live_odds=True,
                    risk_profile="BALANCED"
                )
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    res = loop.run_until_complete(build_ai_ticket(req))
                    portfolio = res.get("portfolio_tickets") or ([res.get("ticket")] if res.get("ticket") else [])
                finally:
                    loop.close()

            # Decision Gate: If available matches fall short of target count and allow_partial is False
            if not allow_partial and portfolio:
                first_slip = portfolio[0]
                approved_legs = first_slip.get("approved_legs") or []
                acc_odds = float(first_slip.get("accumulated_odds") or 1.0)
                if len(approved_legs) < (target_games * 0.85):
                    self.render_under_capacity_decision_card(chat_id, {
                        "market_type": "games",
                        "target_games": target_games,
                        "available_count": len(approved_legs),
                        "available_odds": acc_odds,
                        "time_horizon": time_horizon
                    })
                    return

            dispatched = 0
            for slip in portfolio:
                slip_idx = slip.get("ticket_index", dispatched + 1)
                approved_legs = slip.get("approved_legs") or []
                if not approved_legs:
                    continue

                booking_code = slip.get("booking_code")
                share_url = slip.get("share_url")
                acc_odds = slip.get("accumulated_odds") or 1.0
                comb_prob = (slip.get("combined_probability") or 0.60) * 100.0

                title = (
                    f"⚽ StatIQ Elite {len(approved_legs)}-Match Slip — Slip #{slip_idx} of {len(portfolio)}"
                    if len(portfolio) > 1
                    else f"⚽ StatIQ Elite {len(approved_legs)}-Match Slip"
                )
                extra_note = (
                    f"Picks: {len(approved_legs)} Matches · 🔒 Zero-Overlap Guarantee (100% Unique Fixtures) · Min Odds ≥ 1.15x"
                    if len(portfolio) > 1
                    else f"Picks: {len(approved_legs)} Top Matches · Min Odds ≥ 1.15x"
                )

                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title=title,
                    booking_code=booking_code,
                    share_url=share_url,
                    total_odds=acc_odds,
                    confidence=comb_prob,
                    picks=approved_legs,
                    extra_note=extra_note
                )
                dispatched += 1

            if dispatched == 0:
                self.send_message(chat_id, "⚠️ <b>Notice:</b> No suitable elite fixtures available meeting safety & odds floor right now.")
        except Exception as e:
            logger.error(f"[TelegramBot] Games build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate ticket ({_esc(str(e))}).")

    def handle_goalkicks_command(
        self,
        chat_id: int | str,
        target_odds: float = 2.0,
        prefer_line: str = "UNDER",
        time_horizon: str = "TODAY",
        allow_partial: bool = True
    ):
        """Generates a dedicated Goal Kicks ticket targeting specified odds and directed time horizon."""
        prefer_line_norm = (prefer_line or "UNDER").upper()
        if "OVER" in prefer_line_norm:
            mode = "OVER"
            line_desc = "2.0x FT Goal Kicks OVER (Floor)"
        elif "1H" in prefer_line_norm:
            mode = "1H"
            line_desc = "1st Half Under 8.5/7.5 Goal Kicks"
        elif "DUO" in prefer_line_norm or "BOTH" in prefer_line_norm:
            mode = "DUO"
            line_desc = "Daily 2.0x Goal Kicks Suite (UNDER & OVER)"
        else:
            mode = "UNDER"
            line_desc = "2.0x FT Goal Kicks UNDER (Fortress)"

        target_odds = max(1.5, min(100.0, float(target_odds or 2.0)))
        _, _, _, horizon_desc = TimeHorizonService.get_horizon_bounds(time_horizon)
        self.send_chat_action(chat_id, "typing")
        self.send_message(
            chat_id,
            f"⚡ <b>StatIQ Goal Kicks Engine:</b> Scouting SportyBet board for <b>{line_desc}</b> targeting <b>{target_odds:.2f}x</b> multiplier ({horizon_desc})..."
        )

        try:
            from app.services.goal_kicks_service import goal_kicks_service
            from app.services.rollover_telegram_notifier import RolloverTelegramNotifier

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                if mode == "DUO":
                    duo_res = loop.run_until_complete(
                        goal_kicks_service.build_daily_goal_kicks_duo(
                            time_horizon=time_horizon,
                            target_odds=target_odds
                        )
                    )
                    u = duo_res.get("under_ticket", {})
                    o = duo_res.get("over_ticket", {})
                    dispatched = False
                    if u.get("status") == "SUCCESS":
                        RolloverTelegramNotifier.dispatch_goal_kicks_slip(u, mode_label="FT UNDER", target_chat_id=str(chat_id))
                        dispatched = True
                    if o.get("status") == "SUCCESS":
                        RolloverTelegramNotifier.dispatch_goal_kicks_slip(o, mode_label="FT OVER", target_chat_id=str(chat_id))
                        dispatched = True
                    if not dispatched:
                        self.send_message(chat_id, f"⚠️ <b>Notice:</b> No active matches currently offering verified Goal Kick markets today.")
                    return

                ticket_res = loop.run_until_complete(
                    goal_kicks_service.build_goal_kicks_ticket(
                        target_odds=target_odds,
                        mode=mode,
                        time_horizon=time_horizon,
                        allow_partial=allow_partial
                    )
                )
            finally:
                loop.close()

            if not ticket_res or ticket_res.get("status") != "SUCCESS":
                msg = ticket_res.get("message") if ticket_res else "No active matches offering Goal Kick markets."
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {msg}")
                return

            RolloverTelegramNotifier.dispatch_goal_kicks_slip(ticket_res, mode_label=mode, target_chat_id=str(chat_id))

        except Exception as e:
            logger.error(f"[TelegramBot] Error generating Goal Kicks ticket: {e}")
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate Goal Kicks ticket ({_esc(str(e))}).")
        except Exception as e:
            logger.error(f"[TelegramBot] Goal Kicks build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate Goal Kicks slip ({_esc(str(e))}).")

    def handle_offsides_command(
        self,
        chat_id: int | str,
        target_odds: float = 8.0,
        prefer_line: str = "AUTO",
        time_horizon: str = "TODAY",
        allow_partial: bool = False
    ):
        """Generates a dedicated Offsides ticket targeting specified odds and directed time horizon."""
        target_odds = max(2.0, min(100.0, float(target_odds or 8.0)))
        _, _, _, horizon_desc = TimeHorizonService.get_horizon_bounds(time_horizon)
        line_desc = "Over 1.5 Offsides" if prefer_line == "OVER_1_5" else ("Over 2.5 Offsides" if prefer_line == "OVER_2_5" else "Offsides Over/Under")
        self.send_chat_action(chat_id, "typing")
        self.send_message(
            chat_id,
            f"🚩 <b>StatIQ Offsides Engine:</b> Scouting SportyBet board for <b>{line_desc}</b> targeting <b>{target_odds:.2f}x</b> multiplier ({horizon_desc})..."
        )

        try:
            from app.services.offsides_service import offsides_service

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                ticket_res = loop.run_until_complete(
                    offsides_service.build_offsides_ticket(
                        target_odds=target_odds,
                        prefer_line=prefer_line,
                        time_horizon=time_horizon,
                        allow_partial=allow_partial
                    )
                )
            finally:
                loop.close()

            if not ticket_res:
                self.send_message(chat_id, "⚠️ <b>Notice:</b> No active matches offering Offsides markets.")
                return

            # User Decision Gate: Under-Capacity Confirmation Card
            if ticket_res.get("status") == "INSUFFICIENT_MULTIPLIER":
                self.render_under_capacity_decision_card(chat_id, ticket_res)
                return

            if ticket_res.get("status") != "SUCCESS":
                msg = ticket_res.get("message") or "No active matches offering Offsides markets."
                kb = None
                if time_horizon == "TODAY":
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": "⚡ Check Today + Tomorrow", "callback_data": f"wiz:run:offs:{target_odds}:TODAY_AND_TOMORROW"},
                                {"text": "🔮 Check Tomorrow Only", "callback_data": f"wiz:run:offs:{target_odds}:TOMORROW"}
                            ]
                        ]
                    }
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {msg}", reply_markup=kb)
                return

            picks = ticket_res.get("picks", [])
            code = ticket_res.get("booking_code")
            share_url = ticket_res.get("share_url")
            actual_odds = ticket_res.get("actual_odds", target_odds)
            conf = ticket_res.get("confidence_score", 85.0)
            scout_analysis = ticket_res.get("scout_analysis")

            self._dispatch_ticket_message(
                chat_id=chat_id,
                title=f"🚩 StatIQ {actual_odds:.2f}x Offsides Slip ({horizon_desc})",
                booking_code=code,
                share_url=share_url,
                total_odds=actual_odds,
                confidence=conf,
                picks=picks,
                extra_note="Mono-Market Discipline: 100% Offsides Over/Under (Odds: 1.12–1.35)"
            )

            if scout_analysis:
                self.send_message(chat_id, scout_analysis)
        except Exception as e:
            logger.error(f"[TelegramBot] Offsides build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate Offsides slip ({_esc(str(e))}).")

    def handle_hybrid_command(
        self,
        chat_id: int | str,
        target_odds: float = 10.0,
        time_horizon: str = "TODAY",
        allow_partial: bool = False
    ):
        """Generates a synergy Hybrid Props slip combining Goal Kicks Unders and Offsides Over 1.5."""
        target_odds = max(2.0, min(100.0, float(target_odds or 10.0)))
        _, _, _, horizon_desc = TimeHorizonService.get_horizon_bounds(time_horizon)
        self.send_chat_action(chat_id, "typing")
        self.send_message(
            chat_id,
            f"⚡ <b>StatIQ Hybrid Props Engine:</b> Scouting SportyBet board for <b>Goal Kicks + Offsides Synergy</b> targeting <b>{target_odds:.2f}x</b> multiplier ({horizon_desc})..."
        )

        try:
            from app.services.hybrid_props_service import hybrid_props_service

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                ticket_res = loop.run_until_complete(
                    hybrid_props_service.build_hybrid_ticket(
                        target_odds=target_odds,
                        time_horizon=time_horizon,
                        allow_partial=allow_partial
                    )
                )
            finally:
                loop.close()

            if not ticket_res:
                self.send_message(chat_id, "⚠️ <b>Notice:</b> No active matches offering Prop markets.")
                return

            # User Decision Gate: Under-Capacity Confirmation Card
            if ticket_res.get("status") == "INSUFFICIENT_MULTIPLIER":
                self.render_under_capacity_decision_card(chat_id, ticket_res)
                return

            if ticket_res.get("status") != "SUCCESS":
                msg = ticket_res.get("message") or "No active matches offering Prop markets."
                kb = None
                if time_horizon == "TODAY":
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": "⚡ Check Today + Tomorrow", "callback_data": f"wiz:run:hybrid:{target_odds}:TODAY_AND_TOMORROW"},
                                {"text": "🔮 Check Tomorrow Only", "callback_data": f"wiz:run:hybrid:{target_odds}:TOMORROW"}
                            ]
                        ]
                    }
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {msg}", reply_markup=kb)
                return

            picks = ticket_res.get("picks", [])
            code = ticket_res.get("booking_code")
            share_url = ticket_res.get("share_url")
            actual_odds = ticket_res.get("actual_odds", target_odds)
            conf = ticket_res.get("confidence_score", 80.0)
            scout_analysis = ticket_res.get("scout_analysis")
            gk_cnt = ticket_res.get("gk_count", 0)
            offs_cnt = ticket_res.get("offs_count", 0)

            self._dispatch_ticket_message(
                chat_id=chat_id,
                title=f"⚡ StatIQ {actual_odds:.2f}x Hybrid Props Slip ({horizon_desc})",
                booking_code=code,
                share_url=share_url,
                total_odds=actual_odds,
                confidence=conf,
                picks=picks,
                extra_note=f"Tactical Synergy: {gk_cnt} Goal Kick Cushions + {offs_cnt} Offside Bankers ({len(picks)} Legs)"
            )

            if scout_analysis:
                self.send_message(chat_id, scout_analysis)
        except Exception as e:
            logger.error(f"[TelegramBot] Hybrid build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate Hybrid Props slip ({_esc(str(e))}).")

    def handle_mono_command(
        self,
        chat_id: int | str,
        market_query: str = "0.5_1h",
        target_odds: float = 10.0,
        time_horizon: str = "TODAY",
        allow_partial: bool = False
    ):
        """Generates a dedicated single-market (mono) ticket targeting specified odds and directed time horizon."""
        target_odds = max(2.0, min(100.0, float(target_odds or 10.0)))
        _, _, _, horizon_desc = TimeHorizonService.get_horizon_bounds(time_horizon)

        from app.services.dynamic_market_engine import DynamicMarketEngine, PRESET_MARKET_PROFILES
        profile = PRESET_MARKET_PROFILES.get(market_query) or DynamicMarketEngine.resolve_market_intent(market_query)
        label = profile.get("label", market_query)

        self.send_chat_action(chat_id, "typing")
        self.send_message(
            chat_id,
            f"🎯 <b>StatIQ Dynamic Market Engine:</b> Scouting SportyBet board for <b>{label}</b> targeting <b>{target_odds:.2f}x</b> multiplier ({horizon_desc})..."
        )

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                ticket_res = loop.run_until_complete(
                    DynamicMarketEngine.build_mono_market_ticket(
                        market_query=market_query,
                        target_odds=target_odds,
                        time_horizon=time_horizon,
                        allow_partial=allow_partial
                    )
                )
            finally:
                loop.close()

            if not ticket_res:
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> No active matches offering '{label}'.")
                return

            # User Decision Gate: Under-Capacity Confirmation Card
            if ticket_res.get("status") == "INSUFFICIENT_MULTIPLIER":
                self.render_under_capacity_decision_card(chat_id, ticket_res)
                return

            if ticket_res.get("status") != "SUCCESS":
                msg = ticket_res.get("message") or f"No active matches offering '{label}' right now."
                kb = None
                if time_horizon == "TODAY":
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": "⚡ Check Today + Tomorrow", "callback_data": f"wiz:run:mono_{profile.get('slug', market_query)}:{target_odds}:TODAY_AND_TOMORROW"},
                                {"text": "🔮 Check Tomorrow Only", "callback_data": f"wiz:run:mono_{profile.get('slug', market_query)}:{target_odds}:TOMORROW"}
                            ]
                        ]
                    }
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {msg}", reply_markup=kb)
                return

            picks = ticket_res.get("picks", [])
            code = ticket_res.get("booking_code")
            share_url = ticket_res.get("share_url")
            actual_odds = ticket_res.get("actual_odds", target_odds)
            conf = ticket_res.get("confidence_score", 75.0)
            scout_analysis = ticket_res.get("scout_analysis")

            self._dispatch_ticket_message(
                chat_id=chat_id,
                title=f"🎯 StatIQ {actual_odds:.2f}x {label} Slip ({horizon_desc})",
                booking_code=code,
                share_url=share_url,
                total_odds=actual_odds,
                confidence=conf,
                picks=picks,
                extra_note=f"Mono-Market Discipline: 100% {label} (Target: {target_odds:.1f}x)"
            )

            if scout_analysis:
                self.send_message(chat_id, scout_analysis)
        except Exception as e:
            logger.error(f"[TelegramBot] Mono build error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error:</b> Failed to generate {label} slip ({_esc(str(e))}).")

    def handle_basketball_command(
        self,
        chat_id: int | str,
        target_odds: float = 2.0,
        session_slate: str = "ALL"
    ):
        """Generates dedicated basketball cushion slips or multi-odds accumulators."""
        is_large = target_odds > 2.5
        slate_desc = " (Midnight NBA/USA)" if session_slate == "MIDNIGHT" else (" (Daytime Euro/Asia)" if session_slate == "DAYTIME" else "")
        self.send_chat_action(chat_id, "typing")
        if is_large:
            self.send_message(
                chat_id,
                f"🏀 <b>StatIQ Basketball Multiplier Engine:</b>\n"
                f"Scouting live board for <b>{target_odds:.1f}x Multiplier Accumulator</b>{slate_desc} across diverse varieties (Cushion Overs, Team Totals, 1st Half/Quarter)..."
            )
        else:
            self.send_message(
                chat_id,
                f"🏀 <b>StatIQ Basketball Quant Engine:</b>\n"
                f"Scouting live board for <b>3 Banker Cushion Legs (1.23x – 1.28x)</b> targeting <b>2.00x multiplier</b>{slate_desc}..."
            )

        try:
            from app.basketball.basketball_ticket_builder import BasketballTicketBuilder
            from app.basketball.basketball_telegram_notifier import BasketballTelegramNotifier

            if is_large:
                slip = BasketballTicketBuilder.build_accumulator_slip(
                    target_odds=target_odds,
                    session_slate=session_slate,
                    min_leg_odds=1.22,
                    max_leg_odds=1.35
                )
            else:
                slip = BasketballTicketBuilder.build_daily_2x_cushion_slip(
                    session_slate=session_slate,
                    min_leg_odds=1.23,
                    max_leg_odds=1.28,
                    target_legs=3
                )

            if slip.get("status") == "SUCCESS":
                custom_title = f"🏀 <b>StatIQ {slip.get('actual_odds', target_odds):.1f}x Basketball Multiplier</b>" if is_large else "🎯 <b>StatIQ Daily 2.0x Basketball Cushion Slip</b>"
                BasketballTelegramNotifier.dispatch_daily_2x_slip(slip, custom_title=custom_title)
            else:
                self.send_message(
                    chat_id,
                    f"⚠️ <b>Basketball Notice:</b> {slip.get('message', 'Unable to build basketball ticket at this moment.')}"
                )
        except Exception as e:
            logger.error(f"[TelegramBot] Error generating basketball slip: {e}")
            self.send_message(chat_id, f"⚠️ Error generating basketball ticket: {_esc(str(e))}")

    def handle_remove_command(
        self,
        chat_id: int | str,
        code: str,
        mode: str = "REMOVE",
        target_mode: str = "GAMES",
        target_val: float = 15,
        num_tickets: int = 1,
        confirmed_action: Optional[str] = None
    ):
        """
        Audits and purges an external SportyBet ticket using live odds, H2H, and match dynamics.
        Purges even-strength 50-50 traps, underdogs, and sub-1.15 legs. Preserves bettor's exact picks as-is.
        Supports interactive audit alerts with 3 user directives (SINGLE, TOPUP, OVERRIDE).
        """
        code = code.strip().upper()
        self.send_chat_action(chat_id, "typing")
        mode_desc = f"{int(target_val)} games" if target_mode == "GAMES" else f"{target_val:.1f}x odds"
        variant_desc = f"{num_tickets} separate slips (Zero Overlap)" if num_tickets > 1 else "1 core slip"

        try:
            from app.adapters.bookmaker_adapter import SportyBetAdapter
            from app.services.ticket_reeditor import re_edit_ticket

            # Step 1: Decode booking code
            adapter = SportyBetAdapter()
            decoded = adapter.fetch_booking_code_details(code, "ng")
            selections = decoded.get("selections") or []

            if not selections:
                err_msg = decoded.get("error") or "Please confirm that the code is active on SportyBet Nigeria."
                logger.warning(f"[TelegramBot] Failed to decode code {code}: {decoded}")
                self.send_message(
                    chat_id,
                    f"⚠️ <b>Could not load SportyBet code <code>{code}</code>.</b>\n"
                    f"{err_msg}"
                )
                return

            original_count = len(selections)
            target_games = int(target_val) if target_mode == "GAMES" else 15
            target_odds = float(target_val) if target_mode == "ODDS" else 20.0

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                # ── STEP 2: AUDIT SCAN ──
                allow_override = (confirmed_action == "OVERRIDE")
                eff_num_t = 1 if confirmed_action == "SINGLE" else num_tickets

                res = loop.run_until_complete(
                    re_edit_ticket(
                        selections=selections,
                        target_odds=target_odds,
                        mode=mode,
                        target_mode=target_mode,
                        target_games=target_games,
                        num_tickets=eff_num_t,
                        allow_volatile_override=allow_override
                    )
                )

                removed_selections = res.get("removed_selections") or []
                final_selections = res.get("final_selections") or []
                all_safe_selections = res.get("all_safe_selections") or final_selections
                dropped_count = len(removed_selections)
                safe_count = len(all_safe_selections)

                portfolio_slips = res.get("portfolio_tickets") or []

                # Calculate required game count to fill the requested tickets cleanly
                if target_mode == "GAMES":
                    needed_games = target_games * num_tickets
                    is_pool_constrained = (num_tickets > 1 and safe_count < needed_games)
                else:
                    # Dynamic Capacity Check:
                    # 1. If re_edit_ticket already cleanly assembled the requested number of tickets meeting target odds
                    if len(portfolio_slips) >= num_tickets and all(s.get("new_total_odds", 0) >= (target_odds * 0.80) for s in portfolio_slips):
                        is_pool_constrained = False
                        needed_games = sum(len(s.get("final_selections", [])) for s in portfolio_slips)
                    else:
                        # 2. Calculate based on the ACTUAL average odds of the uploaded safe matches
                        avg_odds = (sum(float(s.get("odds") or 1.25) for s in all_safe_selections) / max(1, len(all_safe_selections))) if all_safe_selections else 1.25
                        effective_base = max(1.18, min(1.45, avg_odds))
                        needed_per_t = max(4, int(math.ceil(math.log(max(1.5, target_odds), effective_base))))
                        needed_games = needed_per_t * num_tickets
                        is_pool_constrained = (num_tickets > 1 and safe_count < needed_games)

                # ── STEP 3: INTERACTIVE AUDIT CONFIRMATION IF GAMES ARE DROPPED & UNCONFIRMED ──
                # Separate started/expired games from tactical risky games
                started_selections = [
                    r for r in removed_selections 
                    if r.get("classification") == "EXPIRED" or any(k in str(r.get("reason", "")).lower() for k in ["live", "started", "expired", "kickoff", "ongoing", "concluded"])
                ]
                started_cnt = len(started_selections)
                unstarted_count = max(0, original_count - started_cnt)

                risky_selections = [r for r in removed_selections if r not in started_selections]
                risky_cnt = len(risky_selections)

                # Categorize tactical reasons for transparent breakdown
                youth_cnt = sum(1 for r in risky_selections if any(k in str(r.get("reason", "")).lower() for k in ["youth", "u21", "u20", "u19", "u18", "reserve"]))
                odds_cnt = sum(1 for r in risky_selections if "below 1.15" in str(r.get("reason", "")).lower())
                trap_cnt = sum(1 for r in risky_selections if "50-50" in str(r.get("reason", "")).lower() or "trap" in str(r.get("reason", "")).lower() or "underdog" in str(r.get("reason", "")).lower())

                reason_bits = []
                if youth_cnt > 0: reason_bits.append(f"{youth_cnt} U20/U21 Youth matches")
                if odds_cnt > 0: reason_bits.append(f"{odds_cnt} Sub-1.15 Odds")
                if trap_cnt > 0: reason_bits.append(f"{trap_cnt} Even/Underdog Traps")
                reason_str = f"({', '.join(reason_bits)})" if reason_bits else ""

                btn_val_str = f"{target_val:.1f}x" if target_mode == "ODDS" else f"{int(target_val)} Games"

                if confirmed_action is None and (risky_cnt > 0 or is_pool_constrained):
                    breakdown_lines = [
                        f"📊 <b>Input Breakdown:</b>",
                        f"• Total Games Uploaded: <b>{original_count}</b>"
                    ]
                    if started_cnt > 0:
                        breakdown_lines.append(f"• ⏱️ <b>Started / Kicked Off:</b> <b>{started_cnt} Games</b> <i>(Automatically removed)</i>")
                        breakdown_lines.append(f"• ⏳ <b>Active Unstarted Pool:</b> <b>{unstarted_count} Games</b>")

                    if risky_cnt > 0:
                        breakdown_lines.append(f"• ⚠️ <b>Flagged Tactical Risk:</b> <b>{risky_cnt} Games</b> <i>{reason_str}</i>")

                    breakdown_lines.append(f"• ✅ <b>Verified Safe Matches to Use:</b> <b>{safe_count} Games</b>")
                    breakdown_str = "\n".join(breakdown_lines)

                    if is_pool_constrained:
                        # 4-Option Streamlined Audit Menu
                        audit_text = (
                            f"🛡️ <b>StatIQ Ticket Audit: Code <code>{code}</code></b>\n\n"
                            f"{breakdown_str}\n\n"
                            f"⚠️ <b>Distribution Notice:</b>\n"
                            f"You requested <b>{num_tickets} tickets targeting {mode_desc}</b> (requires {needed_games}+ games for zero overlap).\n"
                            f"<b>{safe_count} safe unstarted matches</b> cannot cleanly fill {num_tickets} separate {mode_desc} slips without repeating games or lowering odds.\n\n"
                            f"<b>How would you like to proceed?</b>"
                        )
                        keyboard = {
                            "inline_keyboard": [
                                [
                                    {"text": f"🎯 Generate 1 Clean {btn_val_str} Slip (Recommended)", "callback_data": f"aud:sin:{code}:{mode}:{target_mode}:{target_val}"}
                                ],
                                [
                                    {"text": f"🌐 Top-Up from Live Board ({num_tickets} Slips @ {btn_val_str})", "callback_data": f"aud:top:{code}:{mode}:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"✂️ Split {safe_count} Safe Games into {num_tickets} Slips", "callback_data": f"aud:proc:{code}:{mode}:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"⚡ Keep All {unstarted_count} Unstarted Games (Override)", "callback_data": f"aud:ovr:{code}:{mode}:{target_mode}:{target_val}:{num_tickets}"}
                                ]
                            ]
                        }
                        self.send_message(chat_id, audit_text, reply_markup=keyboard)
                        return
                    else:
                        # 1 Ticket requested or safe matches sufficient: confirm safe vs override
                        slips_desc = f"{num_tickets} Slips ({btn_val_str} each)" if num_tickets > 1 else f"1 {btn_val_str} Slip"
                        audit_text = (
                            f"🛡️ <b>StatIQ Ticket Audit: Code <code>{code}</code></b>\n\n"
                            f"{breakdown_str}\n\n"
                            f"The remaining <b>{safe_count} safe unstarted matches</b> can cleanly build your requested <b>{slips_desc}</b> with <b>Strict Zero-Overlap</b>.\n\n"
                            f"<b>Select your preference:</b>"
                        )
                        btn_action = "proc" if num_tickets > 1 else "sin"
                        keyboard = {
                            "inline_keyboard": [
                                [
                                    {"text": f"✅ Proceed with {slips_desc}", "callback_data": f"aud:{btn_action}:{code}:{mode}:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"⚡ Keep All {unstarted_count} Unstarted Games (Override)", "callback_data": f"aud:ovr:{code}:{mode}:{target_mode}:{target_val}:{num_tickets}"}
                                ]
                            ]
                        }
                        self.send_message(chat_id, audit_text, reply_markup=keyboard)
                        return

                # ── STEP 4: TOP-UP IMPLEMENTATION IF USER SELECTED TOPUP ──
                if confirmed_action == "TOPUP":
                    from app.services.elite_rollover_engine import EliteRolloverEngine
                    live_events = loop.run_until_complete(EliteRolloverEngine.fetch_sportybet_today_events(max_pages=15, today_only=True, force_refresh=True))
                    live_cands = EliteRolloverEngine.evaluate_elite_rollover_candidates(live_events, max_leg_odds=1.45)
                    existing_eids = {str(s.get("event_id")).lower() for s in final_selections}

                    needed_extra = max(0, needed_games - len(final_selections))
                    added_bankers = []
                    for c in live_cands:
                        eid = str(c.get("event_id")).lower()
                        if eid not in existing_eids and eid not in {x["event_id"].lower() for x in added_bankers}:
                            added_bankers.append({
                                "event_id": c["event_id"],
                                "fixture_id": c["event_id"],
                                "game_id": c["event_id"],
                                "provider_event_id": c["event_id"],
                                "home_team": c["home_team"],
                                "away_team": c["away_team"],
                                "competition": c["competition"],
                                "market_name": c["market_desc"],
                                "selection_name": c["selection_desc"],
                                "odds": c["odds"],
                                "estimated_odds": c["odds"],
                                "estimated_prob": c["model_probability"],
                                "provider_market_id": str(c["market_id"]),
                                "provider_outcome_id": str(c["outcome_id"]),
                                "provider_specifier": c.get("specifier") or "",
                                "status": "UPCOMING"
                            })
                            if len(added_bankers) >= needed_extra:
                                break

                    topped_up_pool = final_selections + added_bankers
                    res = loop.run_until_complete(
                        re_edit_ticket(
                            selections=topped_up_pool,
                            target_odds=target_odds,
                            mode=mode,
                            target_mode=target_mode,
                            target_games=target_games,
                            num_tickets=num_tickets,
                            allow_volatile_override=False
                        )
                    )

                portfolio = res.get("portfolio_tickets") or []
                if not portfolio and res.get("final_selections"):
                    portfolio = [{
                        "ticket_index": 1,
                        "final_selections": res.get("final_selections"),
                        "new_total_odds": res.get("new_total_odds"),
                        "avg_win_prob": res.get("avg_win_prob")
                    }]

                if not portfolio:
                    self.send_message(chat_id, "⚠️ <b>Audit Result:</b> None of the matches in this ticket met the safety cushion threshold.")
                    return

                # Book each slip on SportyBet and dispatch
                for slip in portfolio:
                    try:
                        slip_idx = slip.get("ticket_index", 1)
                        final_picks = slip.get("final_selections") or []
                        if not final_picks:
                            continue

                        # Generate live booking code
                        book_res = adapter.generate_booking_code(final_picks, "ng")
                        booked_code = book_res.get("booking_code")
                        booked_url = book_res.get("load_url") or (f"https://www.sportybet.com/ng/?shareCode={booked_code}" if booked_code else None)
                        booked_picks = book_res.get("booked_selections") or final_picks

                        acc_odd = 1.0
                        for p in booked_picks:
                            acc_odd *= float(p.get("odds") or 1.20)

                        if confirmed_action == "SINGLE":
                            slip_title = f"🎯 Purged Core Slip ({len(booked_picks)} Matches)"
                            overlap_tag = f"Target: {mode_desc} · Safe Matches Only · Min Odds ≥ 1.15x"
                        elif confirmed_action == "TOPUP":
                            slip_title = f"🌐 Purged & Topped-Up Variant #{slip_idx} ({len(booked_picks)} Matches)"
                            overlap_tag = "🔒 <b>Zero-Overlap Partition:</b> 100% Unique Fixtures (Safe Code Matches + Live Bankers)"
                        elif confirmed_action == "OVERRIDE":
                            slip_title = f"⚡ Bettor Override Variant #{slip_idx} ({len(booked_picks)} Matches)"
                            overlap_tag = "⚠️ <b>User Override:</b> Original Picks Preserved (Includes Youth Matches)"
                        else:
                            slip_title = (
                                f"🛡️ Purged Variant #{slip_idx} ({len(booked_picks)} Matches)"
                                if eff_num_t > 1
                                else f"🛡️ Purged Core Slip ({len(booked_picks)} of {original_count} Matches)"
                            )
                            overlap_tag = (
                                "🔒 <b>Zero-Overlap Partition:</b> 100% Unique Fixtures"
                                if eff_num_t > 1
                                else "Even-Strength & Underdog Traps Purged (Original Picks Preserved)"
                            )

                        self._dispatch_ticket_message(
                            chat_id=chat_id,
                            title=slip_title,
                            booking_code=booked_code,
                            share_url=booked_url,
                            total_odds=round(acc_odd, 2),
                            confidence=round((slip.get("avg_win_prob") or 0.82) * 100.0, 1),
                            picks=booked_picks,
                            extra_note=f"{overlap_tag} · Min Odds ≥ 1.15x Strictly Enforced"
                        )
                    except Exception as slip_err:
                        logger.error(f"[TelegramBot] Error dispatching variant {slip.get('ticket_index')}: {slip_err}")

            finally:
                loop.close()

        except Exception as e:
            logger.error(f"[TelegramBot] Remove error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error processing ticket:</b> {_esc(str(e))}")

    def handle_edit_command(
        self,
        chat_id: int | str,
        code: str,
        mode: str = "EDIT",
        target_mode: str = "GAMES",
        target_val: float = 15,
        num_tickets: int = 1,
        confirmed_action: Optional[str] = None
    ):
        """
        Upgrades risky fixtures in an external SportyBet ticket to verified live SportyBet safety markets
        (Double Chance, Over 1.5, Team Goals). Ensures every upgraded option is active on SportyBet.
        Supports interactive audit alerts with 3 user directives (SINGLE, TOPUP, OVERRIDE).
        """
        code = code.strip().upper()
        self.send_chat_action(chat_id, "typing")
        mode_desc = f"{int(target_val)} games" if target_mode == "GAMES" else f"{target_val:.1f}x odds"

        try:
            from app.adapters.bookmaker_adapter import SportyBetAdapter
            from app.services.ticket_reeditor import re_edit_ticket

            adapter = SportyBetAdapter()
            decoded = adapter.fetch_booking_code_details(code, "ng")
            selections = decoded.get("selections") or []

            if not selections:
                err_msg = decoded.get("error") or "Please confirm that the code is active on SportyBet Nigeria."
                logger.warning(f"[TelegramBot] Failed to decode code {code}: {decoded}")
                self.send_message(
                    chat_id,
                    f"⚠️ <b>Could not load SportyBet code <code>{code}</code>.</b>\n"
                    f"{err_msg}"
                )
                return

            original_count = len(selections)
            target_games = int(target_val) if target_mode == "GAMES" else 15
            target_odds = float(target_val) if target_mode == "ODDS" else 20.0

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                allow_override = (confirmed_action == "OVERRIDE")
                eff_num_t = 1 if confirmed_action == "SINGLE" else num_tickets

                res = loop.run_until_complete(
                    re_edit_ticket(
                        selections=selections,
                        target_odds=target_odds,
                        mode="EDIT",
                        target_mode=target_mode,
                        target_games=target_games,
                        num_tickets=eff_num_t,
                        allow_volatile_override=allow_override
                    )
                )

                removed_selections = res.get("removed_selections") or []
                final_selections = res.get("final_selections") or []
                all_safe_selections = res.get("all_safe_selections") or final_selections
                dropped_count = len(removed_selections)
                safe_count = len(all_safe_selections)

                portfolio_slips = res.get("portfolio_tickets") or []

                if target_mode == "GAMES":
                    needed_games = target_games * num_tickets
                    is_pool_constrained = (num_tickets > 1 and safe_count < needed_games)
                else:
                    if len(portfolio_slips) >= num_tickets and all(s.get("new_total_odds", 0) >= (target_odds * 0.80) for s in portfolio_slips):
                        is_pool_constrained = False
                        needed_games = sum(len(s.get("final_selections", [])) for s in portfolio_slips)
                    else:
                        avg_odds = (sum(float(s.get("odds") or 1.25) for s in all_safe_selections) / max(1, len(all_safe_selections))) if all_safe_selections else 1.25
                        effective_base = max(1.18, min(1.45, avg_odds))
                        needed_per_t = max(4, int(math.ceil(math.log(max(1.5, target_odds), effective_base))))
                        needed_games = needed_per_t * num_tickets
                        is_pool_constrained = (num_tickets > 1 and safe_count < needed_games)

                # ── STEP 3: INTERACTIVE AUDIT CONFIRMATION IF GAMES ARE DROPPED & UNCONFIRMED ──
                started_selections = [
                    r for r in removed_selections 
                    if r.get("classification") == "EXPIRED" or any(k in str(r.get("reason", "")).lower() for k in ["live", "started", "expired", "kickoff", "ongoing", "concluded"])
                ]
                started_cnt = len(started_selections)
                unstarted_count = max(0, original_count - started_cnt)

                risky_selections = [r for r in removed_selections if r not in started_selections]
                risky_cnt = len(risky_selections)

                youth_cnt = sum(1 for r in risky_selections if any(k in str(r.get("reason", "")).lower() for k in ["youth", "u21", "u20", "u19", "u18", "reserve"]))
                odds_cnt = sum(1 for r in risky_selections if "below 1.15" in str(r.get("reason", "")).lower())
                trap_cnt = sum(1 for r in risky_selections if "50-50" in str(r.get("reason", "")).lower() or "trap" in str(r.get("reason", "")).lower() or "underdog" in str(r.get("reason", "")).lower())

                reason_bits = []
                if youth_cnt > 0: reason_bits.append(f"{youth_cnt} U20/U21 Youth matches")
                if odds_cnt > 0: reason_bits.append(f"{odds_cnt} Sub-1.15 Odds")
                if trap_cnt > 0: reason_bits.append(f"{trap_cnt} Even/Underdog Traps")
                reason_str = f"({', '.join(reason_bits)})" if reason_bits else ""

                btn_val_str = f"{target_val:.1f}x" if target_mode == "ODDS" else f"{int(target_val)} Games"

                if confirmed_action is None and (risky_cnt > 0 or is_pool_constrained):
                    breakdown_lines = [
                        f"📊 <b>Input Breakdown:</b>",
                        f"• Total Games Uploaded: <b>{original_count}</b>"
                    ]
                    if started_cnt > 0:
                        breakdown_lines.append(f"• ⏱️ <b>Started / Kicked Off:</b> <b>{started_cnt} Games</b> <i>(Automatically removed)</i>")
                        breakdown_lines.append(f"• ⏳ <b>Active Unstarted Pool:</b> <b>{unstarted_count} Games</b>")

                    if risky_cnt > 0:
                        breakdown_lines.append(f"• ⚠️ <b>Flagged Tactical Risk:</b> <b>{risky_cnt} Games</b> <i>{reason_str}</i>")

                    breakdown_lines.append(f"• ✅ <b>Verified Upgradable Matches to Use:</b> <b>{safe_count} Games</b>")
                    breakdown_str = "\n".join(breakdown_lines)

                    if is_pool_constrained:
                        audit_text = (
                            f"⚡ <b>StatIQ Upgrade Audit: Code <code>{code}</code></b>\n\n"
                            f"{breakdown_str}\n\n"
                            f"⚠️ <b>Distribution Notice:</b>\n"
                            f"You requested <b>{num_tickets} tickets targeting {mode_desc}</b> (requires {needed_games}+ games for zero overlap).\n"
                            f"<b>{safe_count} safe unstarted matches</b> cannot cleanly fill {num_tickets} separate {mode_desc} slips without repeating games or lowering odds.\n\n"
                            f"<b>How would you like to proceed?</b>"
                        )
                        keyboard = {
                            "inline_keyboard": [
                                [
                                    {"text": f"🎯 Generate 1 Clean {btn_val_str} Slip (Recommended)", "callback_data": f"aud:sin:{code}:EDIT:{target_mode}:{target_val}"}
                                ],
                                [
                                    {"text": f"🌐 Top-Up from Live Board ({num_tickets} Slips @ {btn_val_str})", "callback_data": f"aud:top:{code}:EDIT:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"✂️ Split {safe_count} Safe Games into {num_tickets} Slips", "callback_data": f"aud:proc:{code}:EDIT:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"⚡ Keep All {unstarted_count} Unstarted Games (Override)", "callback_data": f"aud:ovr:{code}:EDIT:{target_mode}:{target_val}:{num_tickets}"}
                                ]
                            ]
                        }
                        self.send_message(chat_id, audit_text, reply_markup=keyboard)
                        return
                    else:
                        slips_desc = f"{num_tickets} Slips ({btn_val_str} each)" if num_tickets > 1 else f"1 {btn_val_str} Slip"
                        audit_text = (
                            f"⚡ <b>StatIQ Upgrade Audit: Code <code>{code}</code></b>\n\n"
                            f"{breakdown_str}\n\n"
                            f"The remaining <b>{safe_count} safe unstarted matches</b> can cleanly build your upgraded <b>{slips_desc}</b> with <b>Strict Zero-Overlap</b>.\n\n"
                            f"<b>Select your preference:</b>"
                        )
                        btn_action = "proc" if num_tickets > 1 else "sin"
                        keyboard = {
                            "inline_keyboard": [
                                [
                                    {"text": f"✅ Proceed with {slips_desc}", "callback_data": f"aud:{btn_action}:{code}:EDIT:{target_mode}:{target_val}:{num_tickets}"}
                                ],
                                [
                                    {"text": f"⚡ Keep All {unstarted_count} Unstarted Games (Override)", "callback_data": f"aud:ovr:{code}:EDIT:{target_mode}:{target_val}:{num_tickets}"}
                                ]
                            ]
                        }
                        self.send_message(chat_id, audit_text, reply_markup=keyboard)
                        return

                if confirmed_action == "TOPUP":
                    from app.services.elite_rollover_engine import EliteRolloverEngine
                    live_events = loop.run_until_complete(EliteRolloverEngine.fetch_sportybet_today_events(max_pages=15, today_only=True, force_refresh=True))
                    live_cands = EliteRolloverEngine.evaluate_elite_rollover_candidates(live_events, max_leg_odds=1.45)
                    existing_eids = {str(s.get("event_id")).lower() for s in final_selections}

                    needed_extra = max(0, needed_games - len(final_selections))
                    added_bankers = []
                    for c in live_cands:
                        eid = str(c.get("event_id")).lower()
                        if eid not in existing_eids and eid not in {x["event_id"].lower() for x in added_bankers}:
                            added_bankers.append({
                                "event_id": c["event_id"],
                                "fixture_id": c["event_id"],
                                "game_id": c["event_id"],
                                "provider_event_id": c["event_id"],
                                "home_team": c["home_team"],
                                "away_team": c["away_team"],
                                "competition": c["competition"],
                                "market_name": c["market_desc"],
                                "selection_name": c["selection_desc"],
                                "odds": c["odds"],
                                "estimated_odds": c["odds"],
                                "estimated_prob": c["model_probability"],
                                "provider_market_id": str(c["market_id"]),
                                "provider_outcome_id": str(c["outcome_id"]),
                                "provider_specifier": c.get("specifier") or "",
                                "status": "UPCOMING"
                            })
                            if len(added_bankers) >= needed_extra:
                                break

                    topped_up_pool = final_selections + added_bankers
                    res = loop.run_until_complete(
                        re_edit_ticket(
                            selections=topped_up_pool,
                            target_odds=target_odds,
                            mode="EDIT",
                            target_mode=target_mode,
                            target_games=target_games,
                            num_tickets=num_tickets,
                            allow_volatile_override=False
                        )
                    )

                portfolio = res.get("portfolio_tickets") or []
                if not portfolio and res.get("final_selections"):
                    portfolio = [{
                        "ticket_index": 1,
                        "final_selections": res.get("final_selections"),
                        "new_total_odds": res.get("new_total_odds"),
                        "avg_win_prob": res.get("avg_win_prob")
                    }]

                if not portfolio:
                    self.send_message(chat_id, "⚠️ <b>Audit Result:</b> None of the matches in this ticket met the safety cushion threshold.")
                    return

                for slip in portfolio:
                    slip_idx = slip.get("ticket_index", 1)
                    final_picks = slip.get("final_selections") or []
                    if not final_picks:
                        continue

                    book_res = adapter.generate_booking_code(final_picks, "ng")
                    booked_code = book_res.get("booking_code")
                    booked_url = book_res.get("load_url") or (f"https://www.sportybet.com/ng/?shareCode={booked_code}" if booked_code else None)
                    booked_picks = book_res.get("booked_selections") or final_picks

                    acc_odd = 1.0
                    for p in booked_picks:
                        acc_odd *= float(p.get("odds") or 1.20)

                    if confirmed_action == "SINGLE":
                        slip_title = f"⚡ Upgraded Core Slip ({len(booked_picks)} Matches)"
                        overlap_tag = f"Target: {mode_desc} · Verified Safe Upgrades · Min Odds ≥ 1.15x"
                    elif confirmed_action == "TOPUP":
                        slip_title = f"🌐 Upgraded & Topped-Up Variant #{slip_idx} ({len(booked_picks)} Matches)"
                        overlap_tag = "🔒 <b>Zero-Overlap Partition:</b> 100% Unique Fixtures (Upgraded Matches + Live Bankers)"
                    elif confirmed_action == "OVERRIDE":
                        slip_title = f"⚡ Bettor Override Variant #{slip_idx} ({len(booked_picks)} Matches)"
                        overlap_tag = "⚠️ <b>User Override:</b> Original Picks Preserved (Includes Youth Matches)"
                    else:
                        slip_title = (
                            f"⚡ Upgraded Variant #{slip_idx} ({len(booked_picks)} Matches)"
                            if eff_num_t > 1
                            else f"⚡ Upgraded Core Slip ({len(booked_picks)} of {original_count} Matches)"
                        )
                        overlap_tag = (
                            "🔒 <b>Zero-Overlap Partition:</b> 100% Unique Fixtures"
                            if eff_num_t > 1
                            else "Risky Markets Upgraded to Verified SportyBet Safety Lines"
                        )

                    self._dispatch_ticket_message(
                        chat_id=chat_id,
                        title=slip_title,
                        booking_code=booked_code,
                        share_url=booked_url,
                        total_odds=round(acc_odd, 2),
                        confidence=round((slip.get("avg_win_prob") or 0.82) * 100.0, 1),
                        picks=booked_picks,
                        extra_note=f"{overlap_tag} · Min Odds ≥ 1.15x Strictly Enforced"
                    )

            finally:
                loop.close()

        except Exception as e:
            logger.error(f"[TelegramBot] Edit error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error upgrading ticket:</b> {_esc(str(e))}")

            # Step 1: Decode booking code
            adapter = SportyBetAdapter()
            decoded = adapter.fetch_booking_code_details(code, "ng")
            selections = decoded.get("selections") or []

            if not selections:
                err_msg = decoded.get("error") or "Please confirm that the code is active on SportyBet Nigeria."
                logger.warning(f"[TelegramBot] Failed to decode code {code}: {decoded}")
                self.send_message(
                    chat_id,
                    f"⚠️ <b>Could not load SportyBet code <code>{code}</code>.</b>\n"
                    f"{err_msg}"
                )
                return

            original_count = len(selections)

            # Step 2: Run Re-Editor in EDIT mode
            target_games = int(target_val) if target_mode == "GAMES" else 15
            target_odds = float(target_val) if target_mode == "ODDS" else 20.0

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                res = loop.run_until_complete(
                    re_edit_ticket(
                        selections=selections,
                        target_odds=target_odds,
                        mode="EDIT",
                        target_mode=target_mode,
                        target_games=target_games,
                        num_tickets=num_tickets
                    )
                )
            finally:
                loop.close()

            portfolio = res.get("portfolio_tickets") or []
            if not portfolio and res.get("final_selections"):
                portfolio = [{
                    "ticket_index": 1,
                    "final_selections": res.get("final_selections"),
                    "new_total_odds": res.get("new_total_odds"),
                    "avg_win_prob": res.get("avg_win_prob")
                }]

            if not portfolio:
                self.send_message(chat_id, "⚠️ <b>Audit Result:</b> None of the matches in this ticket met the safety cushion threshold.")
                return

            # Book each slip on SportyBet and dispatch
            for slip in portfolio:
                slip_idx = slip.get("ticket_index", 1)
                final_picks = slip.get("final_selections") or []
                if not final_picks:
                    continue

                # Generate live booking code
                book_res = adapter.generate_booking_code(final_picks, "ng")
                booked_code = book_res.get("booking_code")
                booked_url = book_res.get("load_url") or (f"https://www.sportybet.com/ng/?shareCode={booked_code}" if booked_code else None)
                booked_picks = book_res.get("booked_selections") or final_picks

                # Compute odds
                acc_odd = 1.0
                for p in booked_picks:
                    acc_odd *= float(p.get("odds") or 1.20)

                slip_title = (
                    f"⚡ Upgraded Variant #{slip_idx} ({len(booked_picks)} Matches)"
                    if num_tickets > 1
                    else f"⚡ Upgraded Core Slip ({len(booked_picks)} of {original_count} Matches)"
                )
                overlap_tag = (
                    "🔒 <b>Zero-Overlap Partition:</b> 100% Unique Fixtures"
                    if num_tickets > 1
                    else "Risky Markets Upgraded to Verified SportyBet Safety Lines"
                )

                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title=slip_title,
                    booking_code=booked_code,
                    share_url=booked_url,
                    total_odds=round(acc_odd, 2),
                    confidence=round((slip.get("avg_win_prob") or 0.82) * 100.0, 1),
                    picks=booked_picks,
                    extra_note=f"{overlap_tag} · Min Odds ≥ 1.15x Strictly Enforced"
                )

        except Exception as e:
            logger.error(f"[TelegramBot] Edit error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error upgrading ticket:</b> {_esc(str(e))}")

    # Aliases for backwards compatibility
    handle_trim_command = handle_remove_command
    handle_reedit_command = handle_edit_command

    def handle_portfolio_command(
        self,
        chat_id: int | str,
        code: str,
        target_portfolio: str = "4_SLIPS",
        filter_risky: bool = False
    ):
        """
        Splits a bettor's mega slip into a diversified 4-slip or 2-slip investment portfolio.
        Can run unfiltered (using 100% of bettor's original picks) or filtered (purging risky legs first).
        """
        code = code.strip().upper()
        self.send_chat_action(chat_id, "typing")

        t_port_upper = str(target_portfolio).upper().strip()
        if t_port_upper in ("TRIO", "3", "3_SLIPS", "THREE"):
            mode_desc = "🎯 Trio Portfolio (2x 5.0x + 1x 10.0x)"
            norm_port = "TRIO"
        elif t_port_upper in ("2X_5ODDS", "2X5", "5X_ONLY"):
            mode_desc = "⚡ Double 5.0x (2 Independent Slips)"
            norm_port = "2X_5ODDS"
        elif t_port_upper in ("2X_10ODDS", "2X10", "10X_ONLY"):
            mode_desc = "⚡ Double 10.0x (2 Independent Slips)"
            norm_port = "2X_10ODDS"
        elif t_port_upper in ("SINGLE_5ODDS", "SINGLE", "1X5", "CORE", "SINGLE5", "SINGLE_5", "1X_5ODDS"):
            mode_desc = "🗑️ Single Clean Core (1x 5.0x Slip)"
            norm_port = "SINGLE_5ODDS"
        elif t_port_upper in ("2", "2_SLIPS", "TWO"):
            mode_desc = "2 Slips (1x 5.0x + 1x 10.0x)"
            norm_port = "2_SLIPS"
        elif t_port_upper in ("4", "4_SLIPS", "FOUR"):
            mode_desc = "🚀 4 Diversified Slips (2x 5.0x + 2x 10.0x)"
            norm_port = "4_SLIPS"
        else:
            mode_desc = "🚀 4 Diversified Slips (2x 5.0x + 2x 10.0x)"
            norm_port = "4_SLIPS"

        f_str = str(filter_risky).lower()
        if f_str == "blended":
            filter_desc = "🎲 Smart Blended Diversification (Safe Spine + Isolated Risk)"
        elif f_str in ("filtered", "true", "1"):
            filter_desc = "🛡️ Market-First Audit: Traps Purged"
        else:
            filter_desc = "⚡ Unfiltered: Raw Picks"

        self.send_message(
            chat_id,
            f"⏳ <b>StatIQ Portfolio Splitter:</b> Decoding code <code>{code}</code> and generating {mode_desc} ({filter_desc})..."
        )

        try:
            from app.adapters.bookmaker_adapter import SportyBetAdapter
            from app.services.ticket_reeditor import split_ticket_into_portfolio

            adapter = SportyBetAdapter()
            decoded = adapter.fetch_booking_code_details(code, "ng")
            selections = decoded.get("selections") or []

            if not selections:
                err_msg = decoded.get("error") or "Please verify that the code is active on SportyBet Nigeria."
                logger.warning(f"[TelegramBot] Failed to decode portfolio code {code}: {decoded}")
                self.send_message(
                    chat_id,
                    f"⚠️ <b>Could not load SportyBet code <code>{code}</code>.</b>\n{err_msg}"
                )
                return

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                res = loop.run_until_complete(
                    split_ticket_into_portfolio(
                        selections=selections,
                        target_portfolio=norm_port,
                        filter_risky=filter_risky
                    )
                )
            finally:
                loop.close()

            status = res.get("status")
            if status != "SUCCESS":
                self.send_message(chat_id, f"⚠️ <b>Notice:</b> {res.get('message', 'Could not assemble portfolio slips.')}")
                return

            slips = res.get("portfolio_tickets") or []
            if not slips:
                self.send_message(chat_id, "⚠️ <b>Notice:</b> Not enough unstarted matches in this ticket to construct portfolio.")
                return

            orig_cnt = res.get("original_count", len(selections))
            pool_cnt = res.get("working_pool_count", len(selections))

            header_msg = (
                f"🚀 <b>StatIQ Portfolio Permutation Complete!</b>\n"
                f"📊 <b>Source:</b> <code>{code}</code> ({orig_cnt} Matches ➔ {pool_cnt} Used)\n"
                f"🛡️ <b>Mode:</b> {filter_desc}\n"
                f"🔒 <b>Structure:</b> {mode_desc} with Strategic Leg Distribution"
            )
            self.send_message(chat_id, header_msg)

            for s in slips:
                idx = s.get("ticket_index", 1)
                title = s.get("title", f"Portfolio Slip #{idx}")
                b_code = s.get("booking_code")
                s_url = s.get("share_url")
                odds = s.get("actual_odds", 5.0)
                conf = s.get("confidence_score", 75.0)
                picks = s.get("picks", [])

                self._dispatch_ticket_message(
                    chat_id=chat_id,
                    title=f"🎟️ {title}",
                    booking_code=b_code,
                    share_url=s_url,
                    total_odds=odds,
                    confidence=conf,
                    picks=picks,
                    extra_note=f"Portfolio Slip {idx} of {len(slips)} · Shuffled Permutation Matrix · Min Odds ≥ 1.05x"
                )

        except Exception as e:
            logger.error(f"[TelegramBot] Portfolio split error: {e}", exc_info=True)
            self.send_message(chat_id, f"❌ <b>Error generating portfolio:</b> {_esc(str(e))}")

    def handle_raw_code_detected(self, chat_id: int | str, code: str):
        """When user pastes a booking code, inspect it and offer 1-tap action buttons for /remove, /edit, and /portfolio."""
        code = code.strip().upper()
        self.send_chat_action(chat_id, "typing")

        try:
            from app.adapters.bookmaker_adapter import SportyBetAdapter
            adapter = SportyBetAdapter()
            decoded = adapter.fetch_booking_code_details(code, "ng")
            selections = decoded.get("selections") or []

            if not selections:
                err_msg = decoded.get("error") or "Please verify that the code is valid."
                logger.warning(f"[TelegramBot] Failed to decode raw code {code}: {decoded}")
                self.send_message(
                    chat_id,
                    f"🎟️ Found code <code>{code}</code>, but could not load it from SportyBet Nigeria.\n"
                    f"{err_msg}"
                )
                return

            n_matches = len(selections)
            total_odds = decoded.get("total_odds") or 1.0

            # Step 1: Run 3-Pillar Audit scan across all selections
            from app.services.ticket_reeditor import re_edit_ticket
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                audit_res = loop.run_until_complete(
                    re_edit_ticket(
                        selections=selections,
                        target_odds=50.0,
                        mode="REMOVE",
                        target_mode="ODDS",
                        num_tickets=1
                    )
                )
            finally:
                loop.close()

            safe_picks = audit_res.get("all_safe_selections") or audit_res.get("final_selections") or []
            risky_picks = audit_res.get("removed_selections") or []
            n_safe = len(safe_picks)
            n_risky = len(risky_picks)

            # Step 2: Format Visual Safe Matches List
            safe_lines = []
            for idx, s in enumerate(safe_picks, 1):
                h = s.get("home_team", "Home")
                a = s.get("away_team", "Away")
                p = s.get("selection_name", "")
                o = float(s.get("odds") or s.get("estimated_odds") or 1.25)
                h2h_txt = s.get("h2h_summary")
                badge = f" <i>({h2h_txt})</i>" if h2h_txt and "affirms" in str(h2h_txt) else ""
                safe_lines.append(f"{idx}. <b>{_esc(h)} vs {_esc(a)}</b> ➔ <code>{_esc(p)}</code> @ {o:.2f}x{badge}")

            # Step 3: Format Visual Risky Matches List with Drop Reasons
            risky_lines = []
            for idx, r in enumerate(risky_picks, 1):
                h = r.get("home_team", "Home")
                a = r.get("away_team", "Away")
                p = r.get("selection_name", "")
                o = float(r.get("original_odds") or r.get("odds") or 1.50)
                reason = r.get("reason") or "High variance / low statistical cushion"
                # Keep reason concise for Telegram display
                if ":" in reason:
                    reason = reason.split(":")[-1].strip()
                risky_lines.append(f"{idx}. <b>{_esc(h)} vs {_esc(a)}</b> ➔ <code>{_esc(p)}</code> @ {o:.2f}x\n   ⚠️ <i>{_esc(reason)}</i>")

            # Assemble Visual Breakdown Messages
            safe_block = "\n".join(safe_lines) if safe_lines else "<i>No safe matches detected.</i>"
            risky_block = "\n".join(risky_lines) if risky_lines else "<i>No risky matches detected. 100% of picks verified safe!</i>"

            msg_header = (
                f"🎟️ <b>SportyBet Slip Audit: <code>{code}</code></b>\n"
                f"📊 <b>Total Matches:</b> {n_matches} | ⚡ <b>Original Multiplier:</b> {total_odds:.2f}x\n\n"
                f"🛡️ <b>VERIFIED SAFE MATCHES ({n_safe} Games · Good to Go):</b>\n"
            )

            msg_footer = (
                f"\n\n⚠️ <b>FLAGGED RISKY MATCHES ({n_risky} Games · Traps / Volatile):</b>\n"
                f"{risky_block}\n\n"
                f"👇 <b>Select how to deploy these games:</b>\n"
                f"• <b>Safe Only 🛡️:</b> Drop all {n_risky} risky games. Build slips using only the verified core.\n"
                f"• <b>Smart Blended 🎲:</b> Safe core spine + distribute risky games evenly with 0 overlap!\n"
                f"• <b>Raw ⚡:</b> Keep all {n_matches} original games."
            )

            keyboard_rows = [
                [
                    {"text": "⚡ 2x 10-Odds Slips (Safe 🛡️)", "callback_data": f"port:{code}:2x10:filtered"},
                    {"text": "🔥 2x 5-Odds Slips (Safe 🛡️)", "callback_data": f"port:{code}:2x5:filtered"}
                ],
                [
                    {"text": "🎯 Duo (1x 5.0x + 1x 10.0x · Safe 🛡️)", "callback_data": f"port:{code}:2:filtered"},
                    {"text": "🛡️ Single Core (1x 5.0x)", "callback_data": f"port:{code}:single5:filtered"}
                ],
                [
                    {"text": "✂️ /remove 10 Odds", "callback_data": f"rem:{code}:10:ODDS:1"},
                    {"text": "⚡ /edit 10 Odds (Upgraded)", "callback_data": f"edt:{code}:10:ODDS:1"}
                ],
                [
                    {"text": "✂️ /remove 10 Games (1 Slip)", "callback_data": f"rem:{code}:10:GAMES:1"},
                    {"text": "✂️ /remove 2x 10 Games (0-Overlap)", "callback_data": f"rem:{code}:10:GAMES:2"}
                ],
                [
                    {"text": "⚡ /edit 10 Games (Upgraded)", "callback_data": f"edt:{code}:10:GAMES:1"},
                    {"text": "⚡ /edit 2x 10 Games (0-Overlap)", "callback_data": f"edt:{code}:10:GAMES:2"}
                ],
                [
                    {"text": "🎲 Smart Blended Trio", "callback_data": f"port:{code}:trio:blended"},
                    {"text": "🚀 4 Slips (Safe Only)", "callback_data": f"port:{code}:4:filtered"}
                ]
            ]
            keyboard = {"inline_keyboard": keyboard_rows}

            full_text = msg_header + safe_block + msg_footer
            if len(full_text) <= 3900:
                self.send_message(chat_id, full_text, reply_markup=keyboard)
            else:
                # Split cleanly into 2 messages if list is long
                msg_part1 = msg_header + safe_block
                self.send_message(chat_id, msg_part1)
                msg_part2 = f"⚠️ <b>FLAGGED RISKY MATCHES ({n_risky} Games · Traps / Volatile):</b>\n{risky_block}\n\n👇 <b>Select how to deploy these games:</b>"
                self.send_message(chat_id, msg_part2, reply_markup=keyboard)

        except Exception as e:
            logger.warning(f"[TelegramBot] Code inspection error: {e}")
            self.send_message(chat_id, f"⚠️ Error inspecting booking code: {_esc(str(e))}")

    # ─────────────────────────────────────────────────────────────────────────
    # Helper: Ticket Formatter & Message Dispatcher
    # ─────────────────────────────────────────────────────────────────────────

    def _dispatch_ticket_message(
        self,
        chat_id: int | str,
        title: str,
        booking_code: Optional[str],
        share_url: Optional[str],
        total_odds: float,
        confidence: float,
        picks: List[Dict[str, Any]],
        extra_note: Optional[str] = None
    ):
        """Formats and sends a beautiful, structured StatIQ ticket to Telegram."""
        code_str = booking_code or "N/A"
        url_str = share_url or (f"https://www.sportybet.com/ng/?shareCode={code_str}" if booking_code else "https://www.sportybet.com/ng/")

        # Automatically lock into background live tracking system for auto-settlement
        if booking_code and picks:
            try:
                from app.services.ticket_tracker import lock_ticket
                lock_ticket({
                    "code": booking_code,
                    "mode": "TELEGRAM",
                    "target_odds": total_odds,
                    "total_odds": total_odds,
                    "stake": 1000.0,
                    "selections": picks,
                    "profile_id": str(chat_id),
                    "user_id": str(chat_id),
                    "flex_cut": "OFF",
                })
            except Exception as le:
                logger.debug(f"[TelegramBot] Auto-lock ticket tracking note: {le}")

        lines = [
            f"<b>{_esc(title)}</b>",
            f"⚡ <b>Total Multiplier:</b> <b>{total_odds:.2f}x</b> | <b>Confidence:</b> <b>{confidence:.1f}%</b>",
            f"🎟️ <b>SportyBet Code:</b> <code>{code_str}</code> (Tap to Copy)",
            f"🔗 <a href=\"{url_str}\"><b>Click to Pre-Load on SportyBet</b></a>",
            ""
        ]

        if extra_note:
            lines.insert(2, f"🛡️ <i>{_esc(extra_note)}</i>")

        for i, p in enumerate(picks, 1):
            h = _esc(p.get("home_team") or "Home")
            a = _esc(p.get("away_team") or "Away")
            comp = _esc(p.get("competition") or "Football")
            mkt = _esc(p.get("market_desc") or p.get("market_name") or "Pick")
            sel = _esc(p.get("selection_desc") or p.get("selection_name") or "Selection")
            odd = float(p.get("odds") or p.get("estimated_odds") or 1.25)
            prob = float(p.get("model_probability") or 0.80) * 100.0

            lines.append(f"<b>{i}. {h} vs {a}</b>")
            lines.append(f"   ➔ <b>Pick:</b> {sel} [{mkt}] @ <b>{odd:.2f}</b> (Win: {prob:.0f}%)")

        lines.append("")
        lines.append(f"🎟️ <b>Load Code:</b> <code>{code_str}</code>")
        lines.append(f"🔗 <a href=\"{url_str}\"><b>Open Directly in SportyBet Mobile / Web</b></a>")

        full_text = "\n".join(lines)

        # Telegram 4096 character limit safety splitting if ticket is massive
        if len(full_text) <= 4000:
            self.send_message(chat_id, full_text)
        else:
            chunks = []
            curr = []
            curr_len = 0
            for line in lines:
                if curr_len + len(line) + 2 > 3800:
                    chunks.append("\n".join(curr))
                    curr = [line]
                    curr_len = len(line)
                else:
                    curr.append(line)
                    curr_len += len(line) + 1
            if curr:
                chunks.append("\n".join(curr))

            for chunk in chunks:
                self.send_message(chat_id, chunk)

    # ─────────────────────────────────────────────────────────────────────────
    # Callback Query Dispatcher (Button Clicks)
    # ─────────────────────────────────────────────────────────────────────────

    def handle_callback_query(self, query: Dict[str, Any]):
        """Processes inline button clicks."""
        cq_id = query.get("id")
        data = query.get("data", "")
        message = query.get("message", {})
        chat_id = message.get("chat", {}).get("id") or query.get("from", {}).get("id")
        msg_id = message.get("message_id")

        if not chat_id:
            return

        # Deduplicate callback queries (button clicks)
        if cq_id:
            if cq_id in self._processed_cq_ids_set:
                logger.info(f"[TelegramBot] Duplicate callback query ignored: {cq_id}")
                return
            self._processed_cq_ids.append(cq_id)
            self._processed_cq_ids_set.add(cq_id)
            if len(self._processed_cq_ids) >= 1800:
                self._processed_cq_ids_set = set(self._processed_cq_ids)

        self.answer_callback_query(cq_id, "Processing your request...")

        # Case Wizard: Interactive Tap-to-Build Ticket Wizard
        if data == "wiz:menu":
            self.handle_wizard_menu(chat_id, message_id=msg_id)
            return

        if data == "wiz:mono:pick":
            self.handle_wizard_mono_picker(chat_id, message_id=msg_id)
            return

        if data == "menu:main":
            self.handle_wizard_menu(chat_id, message_id=msg_id)
            return

        if data.startswith("wiz:m:"):
            parts = data.split(":")
            market = parts[2]
            self.handle_wizard_step2(chat_id, market=market, message_id=msg_id)
            return

        if data.startswith("wiz:t:"):
            parts = data.split(":")
            market = parts[2]
            odds = parts[3]
            self.handle_wizard_step3(chat_id, market=market, odds=odds, message_id=msg_id)
            return

        if data.startswith("wiz:run:"):
            parts = data.split(":")
            market = parts[2]
            if market == "games":
                cnt = int(parts[3])
                num_t = int(parts[4]) if len(parts) > 4 else 1
                self.handle_games_command(chat_id, count=cnt, num_tickets=num_t)
            elif market == "hybrid":
                t_odds = float(parts[3])
                t_horiz = parts[4] if len(parts) > 4 else "TODAY"
                self.handle_hybrid_command(chat_id, target_odds=t_odds, time_horizon=t_horiz)
            elif market == "gk":
                t_odds = float(parts[3])
                t_horiz = parts[4] if len(parts) > 4 else "TODAY"
                self.handle_goalkicks_command(chat_id, target_odds=t_odds, prefer_line="1H", time_horizon=t_horiz)
            elif market == "offs":
                t_odds = float(parts[3])
                t_horiz = parts[4] if len(parts) > 4 else "TODAY"
                self.handle_offsides_command(chat_id, target_odds=t_odds, prefer_line="AUTO", time_horizon=t_horiz)
            elif market == "odds":
                t_odds = float(parts[3])
                t_horiz = parts[4] if len(parts) > 4 else "TODAY"
                self.handle_odds_command(chat_id, target_odds=t_odds, num_tickets=1, time_horizon=t_horiz)
            elif market.startswith("mono_"):
                slug = market.replace("mono_", "")
                t_odds = float(parts[3])
                t_horiz = parts[4] if len(parts) > 4 else "TODAY"
                self.handle_mono_command(chat_id, market_query=slug, target_odds=t_odds, time_horizon=t_horiz)
            return

        # Case Decision Gate: Under-Capacity Confirmation Gate
        if data.startswith("dec:"):
            parts = data.split(":")
            subaction = parts[1]

            if subaction == "cancel":
                if msg_id:
                    self.edit_message_text(chat_id, msg_id, "🗑️ <b>Request Cancelled.</b> No ticket was booked.")
                else:
                    self.send_message(chat_id, "🗑️ <b>Request Cancelled.</b> No ticket was booked.")
                return

            market = parts[2]
            target_val = float(parts[3])

            if subaction == "book":
                # dec:book:<market>:<target_val>:<avail_odds>:<horizon>:<prefer>
                horizon = parts[5] if len(parts) > 5 else "TODAY"
                prefer = parts[6] if len(parts) > 6 else "AUTO"
                if market == "gk":
                    self.handle_goalkicks_command(chat_id, target_odds=target_val, prefer_line=prefer, time_horizon=horizon, allow_partial=True)
                elif market == "offs":
                    self.handle_offsides_command(chat_id, target_odds=target_val, prefer_line=prefer, time_horizon=horizon, allow_partial=True)
                elif market == "hybrid":
                    self.handle_hybrid_command(chat_id, target_odds=target_val, time_horizon=horizon, allow_partial=True)
                elif market == "odds":
                    self.handle_odds_command(chat_id, target_odds=target_val, num_tickets=1, time_horizon=horizon, allow_partial=True)
                elif market == "games":
                    self.handle_games_command(chat_id, target_games=int(target_val), num_tickets=1, allow_partial=True)
                elif market == "mono":
                    self.handle_mono_command(chat_id, market_query=prefer, target_odds=target_val, time_horizon=horizon, allow_partial=True)
                return

            elif subaction == "expand":
                # dec:expand:<market>:<target_val>:<horizon>:<prefer>
                horizon = parts[4] if len(parts) > 4 else "TODAY"
                prefer = parts[5] if len(parts) > 5 else "AUTO"
                next_horizon = "TODAY_AND_TOMORROW" if horizon == "TODAY" else ("WEEKEND" if horizon == "TOMORROW" else "WEEKEND")
                if market == "gk":
                    self.handle_goalkicks_command(chat_id, target_odds=target_val, prefer_line=prefer, time_horizon=next_horizon, allow_partial=False)
                elif market == "offs":
                    self.handle_offsides_command(chat_id, target_odds=target_val, prefer_line=prefer, time_horizon=next_horizon, allow_partial=False)
                elif market == "hybrid":
                    self.handle_hybrid_command(chat_id, target_odds=target_val, time_horizon=next_horizon, allow_partial=False)
                elif market == "odds":
                    self.handle_odds_command(chat_id, target_odds=target_val, num_tickets=1, time_horizon=next_horizon, allow_partial=False)
                elif market == "games":
                    self.handle_games_command(chat_id, target_games=int(target_val), num_tickets=1, allow_partial=False)
                elif market == "mono":
                    self.handle_mono_command(chat_id, market_query=prefer, target_odds=target_val, time_horizon=next_horizon, allow_partial=False)
                return


        # Case 0: Automation button (auto:menu, auto:toggle:ro, auto:toggle:5x, auto:toggle:10x, auto:toggle:master, auto:dispatch)
        if data.startswith("auto:"):
            parts = data.split(":")
            subaction = parts[1]
            if subaction == "menu":
                self.handle_auto_command(chat_id)
            elif subaction == "dispatch":
                self.handle_dispatch_command(chat_id)
            elif subaction == "toggle":
                target = parts[2]
                from app.services.rollover_cron_scheduler import rollover_scheduler
                cfg = rollover_scheduler.get_config()
                if target == "ro":
                    curr = cfg.get("enable_rollover_2x", True)
                    rollover_scheduler.save_config({"enable_rollover_2x": not curr})
                elif target == "5x":
                    curr = cfg.get("enable_acca_5x", True)
                    rollover_scheduler.save_config({"enable_acca_5x": not curr})
                elif target == "10x":
                    curr = cfg.get("enable_acca_10x", True)
                    rollover_scheduler.save_config({"enable_acca_10x": not curr})
                elif target == "20x":
                    curr = cfg.get("enable_acca_20x", True)
                    rollover_scheduler.save_config({"enable_acca_20x": not curr})
                elif target == "master":
                    curr = cfg.get("is_enabled", True)
                    rollover_scheduler.save_config({"is_enabled": not curr})
                self.handle_auto_command(chat_id)
            elif subaction == "cycle":
                target = parts[2]
                if target == "days":
                    from app.services.rollover_cron_scheduler import rollover_scheduler
                    cfg = rollover_scheduler.get_config()
                    current_days = set(d.upper() for d in cfg.get("active_days", []))
                    if current_days >= {"MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"}:
                        next_days = ["MON", "TUE", "WED", "THU", "FRI"]
                    elif current_days == {"MON", "TUE", "WED", "THU", "FRI"}:
                        next_days = ["SAT", "SUN"]
                    else:
                        next_days = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
                    rollover_scheduler.save_config({"active_days": next_days})
                    self.handle_auto_command(chat_id)
            return

        if data == "auto:dispatch":
            self.handle_dispatch_command(chat_id)
        if data.startswith("expand_lower:"):
            parts = data.split(":")
            t_odds = float(parts[1])
            t_horiz = parts[2] if len(parts) > 2 else "TODAY"
            self.send_message(
                chat_id,
                f"🔄 <b>Expanding Board:</b> Ingesting competitive <b>vetted mid-tier fixtures</b> with full AI Poisson safety modeling to achieve your <b>{t_odds:.0f}x</b> target...\n"
                f"🛡️ <i>Rigorous H2H dominance and goal expectancy models remain active; youth and low-tier divisions are strictly filtered out.</i>"
            )
            self.handle_odds_command(chat_id, target_odds=t_odds, num_tickets=1, time_horizon=t_horiz, allow_lower_leagues=True)
            return

        if data == "auto:menu":
            self.handle_auto_command(chat_id)
            return

        if data.startswith("camp:won:"):
            day_num = int(data.split(":")[2])
            from app.services.rollover_cron_scheduler import rollover_scheduler
            rollover_scheduler.update_challenge_day(day_num, "WON")
            self.send_message(chat_id, f"✅ <b>Marked Day {day_num} as WON!</b> Compounding ladder advanced.")
            self.handle_challenge_command(chat_id)
            return

        if data.startswith("camp:dismiss"):
            from app.services.rollover_cron_scheduler import rollover_scheduler
            rollover_scheduler.dismiss_campaign()
            self.send_message(chat_id, "🗑️ <b>Compounding Challenge Removed.</b> You can start a fresh challenge anytime with <code>/challenge</code>.")
            return

        if data.startswith("camp:start:"):
            days = int(data.split(":")[2])
            from app.services.rollover_cron_scheduler import rollover_scheduler
            rollover_scheduler.start_challenge(days=days, starting_stake=5000, target_odds=1.50)
            self.send_message(chat_id, f"🚀 <b>Started Fresh {days}-Day Compounding Challenge!</b>")
            self.handle_challenge_command(chat_id)
            return

        # Case 1: Generator button (e.g. gen:odds:1.5:1 or gen:odds:5.0:1, gen:games:10:2, gen:rollover)
        if data.startswith("gen:"):
            parts = data.split(":")
            action = parts[1]
            if action == "rollover":
                self.handle_rollover_command(chat_id)
            elif action == "duo":
                self.handle_duo_command(chat_id, targets=[5.0, 10.0])
            elif action == "goalkicks":
                val = float(parts[2]) if len(parts) > 2 else 10.0
                self.handle_goalkicks_command(chat_id, target_odds=val, prefer_line="1H", time_horizon="TODAY")
            elif action == "offsides":
                val = float(parts[2]) if len(parts) > 2 else 8.0
                self.handle_offsides_command(chat_id, target_odds=val, prefer_line="AUTO", time_horizon="TODAY")
            elif action == "hybrid":
                val = float(parts[2]) if len(parts) > 2 else 10.0
                self.handle_hybrid_command(chat_id, target_odds=val, time_horizon="TODAY")
            elif action == "odds":
                val = float(parts[2]) if len(parts) > 2 else 1.5
                num_t = int(parts[3]) if len(parts) > 3 else 1
                self.handle_odds_command(chat_id, val, num_tickets=num_t)
            elif action == "games":
                val = int(parts[2]) if len(parts) > 2 else 10
                num_t = int(parts[3]) if len(parts) > 3 else 1
                self.handle_games_command(chat_id, val, num_tickets=num_t)

        # Case 2: Code Optimizer (/remove and /edit)
        elif data.startswith("trim:") or data.startswith("edit:") or data.startswith("rem:") or data.startswith("edt:"):
            parts = data.split(":")
            if len(parts) >= 5:
                code = parts[1]
                val = float(parts[2])
                target_mode = parts[3].upper()  # GAMES or ODDS
                num_tickets = int(parts[4])
                is_edit = data.startswith("edit:") or data.startswith("edt:")
                if is_edit:
                    self.handle_edit_command(
                        chat_id=chat_id,
                        code=code,
                        mode="EDIT",
                        target_mode=target_mode,
                        target_val=val,
                        num_tickets=num_tickets
                    )
                else:
                    self.handle_remove_command(
                        chat_id=chat_id,
                        code=code,
                        mode="REMOVE",
                        target_mode=target_mode,
                        target_val=val,
                        num_tickets=num_tickets
                    )

        # Case 2b: Portfolio Splitter
        elif data.startswith("port:"):
            parts = data.split(":")
            if len(parts) >= 3:
                code = parts[1]
                target_port = parts[2].upper()
                filt_mode = parts[3] if len(parts) > 3 else "filtered"
                self.handle_portfolio_command(
                    chat_id=chat_id,
                    code=code,
                    target_portfolio=target_port,
                    filter_risky=filt_mode
                )

        # Case 3: Interactive Audit Actions (aud:sin, aud:top, aud:ovr)
        elif data.startswith("aud:"):
            parts = data.split(":")
            # format: aud:action:code:mode:target_mode:target_val[:num_tickets]
            if len(parts) >= 6:
                subaction = parts[1]
                code = parts[2]
                mode = parts[3]
                target_mode = parts[4]
                target_val = float(parts[5])
                num_t = int(parts[6]) if len(parts) > 6 else 1

                is_edit = (mode == "EDIT")
                handler = self.handle_edit_command if is_edit else self.handle_remove_command

                if subaction == "sin":
                    handler(
                        chat_id=chat_id, code=code, mode=mode,
                        target_mode=target_mode, target_val=target_val,
                        num_tickets=1, confirmed_action="SINGLE"
                    )
                elif subaction == "proc":
                    handler(
                        chat_id=chat_id, code=code, mode=mode,
                        target_mode=target_mode, target_val=target_val,
                        num_tickets=num_t, confirmed_action="PROCEED"
                    )
                elif subaction == "top":
                    handler(
                        chat_id=chat_id, code=code, mode=mode,
                        target_mode=target_mode, target_val=target_val,
                        num_tickets=num_t, confirmed_action="TOPUP"
                    )
                elif subaction == "ovr":
                    handler(
                        chat_id=chat_id, code=code, mode=mode,
                        target_mode=target_mode, target_val=target_val,
                        num_tickets=num_t, confirmed_action="OVERRIDE"
                    )

    @staticmethod
    def _parse_multi_ticket_intent(text: str) -> Optional[Dict[str, Any]]:
        """
        Extracts multi-ticket count and target odds from natural language or commands.
        Handles:
          - '2x 10odds', '2x 10 odds', '2x 10', '2 * 10 odds' -> count=2, target_odds=10.0
          - '2 tickets 10 odds', '2 slips 10 odds' -> count=2, target_odds=10.0
          - '10 odds 2 tickets', '10 odds 2x', '10x 2 tickets' -> count=2, target_odds=10.0
          - '/2x10', '/2x10odds', '/2x5', '/2x5odds', '/3x10' -> count=2, target_odds=10.0 or 5.0
          - '/duo 10', '/duo 10odds', '/duo 10x' -> count=2, target_odds=10.0 (duo specifies 2)
          - '/duo 5', '/duo 5odds' -> count=2, target_odds=5.0
          - '/duo 2', '/duo 2odds' -> count=2, target_odds=2.0
          - '/duo 5 10', '/duo 5 and 10' -> distinct targets [5.0, 10.0]
        """
        raw = text.strip()
        low = raw.lower()

        # Explicit commands with their own dedicated parsers must not be hijacked
        if any(low.startswith(p) for p in [
            "/games", "/matches", "/remove", "/trim", "/edit", "/upgrade",
            "games ", "matches ", "remove ", "trim ", "edit ", "upgrade ",
            "/portfolio", "/split", "/permute", "/distribute", "/rollover", "/roll", "/challenge", "/ladder", "/1h", "/firsthalf"
        ]):
            return None

        # Never hijack messages that are targeted at code auditing, trimming, or editing
        if any(k in low for k in ["remove", "trim", "edit", "upgrade", "audit", "from code", "sharecode"]):
            return None

        # Pattern 0: Direct shortcut commands like /2x10, /2x10odds, /2x5, /2x5odds, /3x10
        m_short = re.match(r"^/(\d+)\s*[xX*]\s*(\d+\.?\d*)(?:odds|x)?\b", low)
        if m_short:
            cnt = int(m_short.group(1))
            odds_val = float(m_short.group(2))
            return {"type": "UNIFORM", "count": max(1, min(4, cnt)), "target_odds": odds_val, "targets": [odds_val] * cnt}

        # Pattern 1: Count x Odds e.g. "2x 10odds", "2x 10 odds", "2x 10", "2 * 10", "2 tickets 10 odds", "2 slips 10 odds"
        m1 = re.search(r"(\d+)\s*(?:x|\*|tickets?|slips?|variants?)\s*(?:of\s+)?(\d+\.?\d*)\s*(?:odds?|x)?", low)
        if m1:
            cnt = int(m1.group(1))
            odds_val = float(m1.group(2))
            if 1.2 <= odds_val <= 100.0 and 1 <= cnt <= 6:
                return {"type": "UNIFORM", "count": max(1, min(4, cnt)), "target_odds": odds_val, "targets": [odds_val] * cnt}

        # Pattern 2: Odds then Count e.g. "10 odds 2 tickets", "10 odds 2x", "10x 2 tickets", "10 odds 2 slips"
        m2 = re.search(r"(\d+\.?\d*)\s*(?:odds?|x)\s*(?:for\s+)?(\d+)\s*(?:x|\*|tickets?|slips?|variants?)", low)
        if m2:
            odds_val = float(m2.group(1))
            cnt = int(m2.group(2))
            if 1.2 <= odds_val <= 100.0 and 1 <= cnt <= 6:
                return {"type": "UNIFORM", "count": max(1, min(4, cnt)), "target_odds": odds_val, "targets": [odds_val] * cnt}

        # Pattern 3: Duo / Dual commands e.g. /duo 10, /duo 5, /duo 5 10, /duo
        if any(low.startswith(cmd) for cmd in [
            "/duo", "/5and10", "/10and5", "/5n10", "/10n5", "/5_10", "/10_5",
            "/combo", "/comboslip", "/dual", "/splitodds", "/twin"
        ]):
            cmd_prefix = low.split()[0]
            rest_of_cmd = low[len(cmd_prefix):].strip()
            nums = [float(n) for n in re.findall(r"(\d+\.?\d*)", rest_of_cmd)]
            if len(nums) >= 2:
                return {"type": "DISTINCT", "targets": nums[:4]}
            elif len(nums) == 1:
                odds_val = nums[0]
                return {"type": "UNIFORM", "count": 2, "target_odds": odds_val, "targets": [odds_val, odds_val]}
            else:
                return {"type": "DISTINCT", "targets": [5.0, 10.0]}

        return None

    def process_message(self, message: Dict[str, Any]):
        """Parses incoming text messages and routes to the correct handler."""
        chat_id = message.get("chat", {}).get("id")
        msg_id = message.get("message_id")
        text = (message.get("text") or "").strip()

        if not chat_id or not text:
            return

        # Deduplication check: strictly prevent processing any message twice
        if msg_id:
            msg_key = f"{chat_id}:{msg_id}"
            if msg_key in self._processed_msg_keys_set:
                logger.info(f"[TelegramBot] Duplicate message ignored: {msg_key}")
                return
            self._processed_msg_keys.append(msg_key)
            self._processed_msg_keys_set.add(msg_key)
            if len(self._processed_msg_keys) >= 1800:
                self._processed_msg_keys_set = set(self._processed_msg_keys)

        # 1. /start or /help
        if text.startswith("/start") or text.startswith("/help"):
            self.handle_start_or_help(chat_id)
            return

        # 1a. Tap-to-Build Wizard: /build, /wizard, /tap, /builder
        low_text = text.lower().strip()
        if low_text in ["/build", "/wizard", "/tap", "/builder", "build", "wizard", "tap to build", "builder"]:
            self.handle_wizard_menu(chat_id)
            return

        # 1b. Lazy Shorthand Shortcuts: h10, gk10, off8, o10, g10 (with optional timeframe: gk10, gk 10 today, off8 that day)
        m_h = re.match(r"^(?:/)?(?:h|hybrid|props)\s*(\d+(?:\.\d+)?)(.*)$", low_text)
        if m_h:
            val = float(m_h.group(1))
            rest = m_h.group(2).strip()
            horizon = TimeHorizonService.normalize_horizon(rest)
            self.handle_hybrid_command(chat_id, target_odds=val, time_horizon=horizon)
            return

        m_gk = re.match(r"^(?:/)?(?:gk|goalkick|goalkicks)(?:\s+(.*))?$", low_text)
        if m_gk:
            args_str = (m_gk.group(1) or "").strip()
            val = 2.0
            val_match = re.search(r"(\d+(?:\.\d+)?)", args_str)
            if val_match:
                val = float(val_match.group(1))

            if "over" in args_str:
                prefer = "OVER"
            elif "under" in args_str:
                prefer = "UNDER"
            elif "1h" in args_str:
                prefer = "1H"
            elif not args_str or "both" in args_str or "duo" in args_str:
                prefer = "DUO"
            else:
                prefer = "UNDER"

            horizon = TimeHorizonService.normalize_horizon(args_str)
            self.handle_goalkicks_command(chat_id, target_odds=val, prefer_line=prefer, time_horizon=horizon)
            return

        m_off = re.match(r"^(?:/)?(?:off|offs|offside|offsides)\s*(\d+(?:\.\d+)?)(.*)$", low_text)
        if m_off:
            val = float(m_off.group(1))
            rest = m_off.group(2).strip()
            prefer = "OVER_1_5" if ("1.5" in rest or "over 1.5" in rest) else ("OVER_2_5" if ("2.5" in rest or "over 2.5" in rest) else ("UNDER_5_5" if ("5.5" in rest or "under 5.5" in rest) else "AUTO"))
            horizon = TimeHorizonService.normalize_horizon(rest)
            self.handle_offsides_command(chat_id, target_odds=val, prefer_line=prefer, time_horizon=horizon)
            return

        m_o = re.match(r"^(?:/)?o\s*(\d+(?:\.\d+)?)(.*)$", low_text)
        if m_o:
            val = float(m_o.group(1))
            rest = m_o.group(2).strip()
            horizon = TimeHorizonService.normalize_horizon(rest)
            self.handle_odds_command(chat_id, target_odds=val, num_tickets=1, time_horizon=horizon)
            return

        m_g = re.match(r"^(?:/)?g\s*(\d+)(.*)$", low_text)
        if m_g:
            cnt = int(m_g.group(1))
            rest = m_g.group(2).strip()
            is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip", " 2 "]) or rest.startswith("2")
            num_tickets = 2 if is_two else 1
            self.handle_games_command(chat_id, count=cnt, num_tickets=num_tickets)
            return

        # 2. Compounding Challenge: /challenge, /ladder, /campaign
        if any(text.startswith(cmd) for cmd in ["/challenge", "/ladder", "/campaign"]):
            self.handle_challenge_command(chat_id)
            return

        # 3. Daily VIP Automation: /auto, /automation, /dispatch, /schedule, /days, /start_auto, /stop_auto
        if any(text.startswith(cmd) for cmd in ["/auto", "/automation", "/autostatus", "/start_auto", "/stop_auto", "/autoon", "/autooff"]):
            self.handle_auto_command(chat_id, text)
            return

        if any(text.startswith(cmd) for cmd in ["/schedule", "/setdays", "/days"]):
            self.handle_schedule_command(chat_id, text)
            return

        if any(text.startswith(cmd) for cmd in ["/dispatch", "/autonow", "/runall", "/runnow"]):
            self.handle_dispatch_command(chat_id)
            return

        # 4. /rollover or /roll
        if text.startswith("/rollover") or text.startswith("/roll"):
            self.handle_rollover_command(chat_id)
            return

        # 4.1 On-demand 1st Half Over 0.5 Scanner: /1h [5|10|15] [eng] [weekend]
        if any(text.lower().startswith(cmd) for cmd in ["/1h", "/firsthalf", "/1hover05"]):
            self.handle_first_half_command(chat_id, text)
            return

        # 4a. Natural Multi-Ticket Intent Parser
        # Handles user patterns:
        #   - "2x 10odds", "2x 10 odds", "2x 10", "2 * 10 odds", "2 tickets 10 odds"
        #   - "10 odds 2 tickets", "10 odds 2x", "10x 2 tickets", "10 odds 2 slips"
        #   - "/2x10", "/2x10odds", "/2x5", "/2x5odds", "/3x10"
        #   - "/duo 10", "/duo 10 odds", "/duo 5", "/duo 2", "/duo 5 10", "/duo"
        #   - "/trio", "/3slips"
        multi_intent = self._parse_multi_ticket_intent(text)
        if multi_intent:
            targets = multi_intent.get("targets") or [5.0, 10.0]
            self.handle_duo_command(chat_id, targets=targets)
            return

        if text.lower().startswith("/trio") or text.lower().startswith("/3slips"):
            self.handle_duo_command(chat_id, targets=[5.0, 5.0, 10.0])
            return

        # 4b. Multi-Multiplier Slips: /duo, /5and10, /10and5, /5n10, /10n5, /5_10, /10_5
        # Simultaneously books multi-target slips with STRICT ZERO-OVERLAP
        if any(text.lower().startswith(cmd) for cmd in [
            "/duo", "/5and10", "/10and5", "/5n10", "/10n5", "/5_10", "/10_5",
            "/combo", "/comboslip", "/dual", "/splitodds", "/twin"
        ]):
            targets = [float(n) for n in re.findall(r"(\d+\.?\d*)", text[4:])]
            if len(targets) == 1:
                targets = [targets[0], targets[0]]
            elif len(targets) < 2:
                targets = [5.0, 10.0]
            self.handle_duo_command(chat_id, targets=targets)
            return

        # Multi-Day / Weekend Horizon Accumulators: /weekend [odds], /longshot [odds], /weekend_acca
        weekend_match = re.match(r"^/(?:weekend|longshot|weekend_acca|sat_sun)\s*(\d+\.?\d*)?(.*)", text, re.IGNORECASE)
        if weekend_match and not text.lower().startswith("/weekend_guide"):
            val_str = weekend_match.group(1)
            val = float(val_str) if val_str else 50.0
            self.handle_odds_command(chat_id, target_odds=val, num_tickets=1, time_horizon="WEEKEND")
            return

        # Midweek European Horizon: /ucl [odds] [horizon], /championsleague [odds] [horizon], /midweek [odds] [horizon]
        ucl_match = re.match(r"^/(?:ucl|championsleague|midweek|european)\s*(\d+\.?\d*)?(.*)", text, re.IGNORECASE)
        if ucl_match:
            val_str = ucl_match.group(1)
            val = float(val_str) if val_str else 25.0
            rest = (ucl_match.group(2) or "").lower().strip()
            horizon = TimeHorizonService.normalize_horizon(rest) if rest else "MIDWEEK_UCL"
            self.handle_odds_command(chat_id, target_odds=val, num_tickets=1, time_horizon=horizon)
            return

        # Dedicated Goal Kicks Accumulator: /goalkicks [under|over|odds] [horizon], /gk [under|over|odds]
        gk_match = re.match(r"^/(?:goalkicks|goalkick|gk|kicks)(?:\s+(.*))?$", text, re.IGNORECASE)
        if gk_match:
            args_str = (gk_match.group(1) or "").strip().lower()
            val = 2.0
            val_match = re.search(r"(\d+(?:\.\d+)?)", args_str)
            if val_match:
                val = float(val_match.group(1))

            if "over" in args_str:
                prefer = "OVER"
            elif "under" in args_str:
                prefer = "UNDER"
            elif "1h" in args_str:
                prefer = "1H"
            elif not args_str or "both" in args_str or "duo" in args_str:
                prefer = "DUO"
            else:
                prefer = "UNDER"

            horizon = TimeHorizonService.normalize_horizon(args_str)
            self.handle_goalkicks_command(chat_id, target_odds=val, prefer_line=prefer, time_horizon=horizon)
            return

        # Dedicated Offsides Accumulator: /offsides [odds] [horizon], /offside [odds] [horizon], /offs [odds] [horizon]
        offs_match = re.match(r"^/(?:offsides|offside|offs)\s*(\d+\.?\d*)?(.*)", text, re.IGNORECASE)
        if offs_match:
            val_str = offs_match.group(1)
            val = float(val_str) if val_str else 8.0
            rest = (offs_match.group(2) or "").lower()
            prefer = "OVER_1_5" if ("1.5" in rest or "over 1.5" in rest) else ("OVER_2_5" if ("2.5" in rest or "over 2.5" in rest) else ("UNDER_5_5" if ("5.5" in rest or "under 5.5" in rest) else "AUTO"))
            horizon = TimeHorizonService.normalize_horizon(rest)
            self.handle_offsides_command(chat_id, target_odds=val, prefer_line=prefer, time_horizon=horizon)
            return

        # Dedicated Hybrid Props Accumulator: /hybrid [odds] [horizon], /props [odds] [horizon], /propmix [odds] [horizon]
        hybrid_match = re.match(r"^/(?:hybrid|props|propmix|synergy)\s*(\d+\.?\d*)?(.*)", text, re.IGNORECASE)
        if hybrid_match:
            val_str = hybrid_match.group(1)
            val = float(val_str) if val_str else 10.0
            rest = (hybrid_match.group(2) or "").lower()
            horizon = TimeHorizonService.normalize_horizon(rest)
            self.handle_hybrid_command(chat_id, target_odds=val, time_horizon=horizon)
            return

        # Dedicated Mono-Market Dynamic Accumulator: /mono [query] [odds] [horizon], /singlemarket, /only
        # Examples: /mono 0.5 1h 10 | /mono over 1.5 10 today | /mono btts 5 | /mono (opens picker)
        mono_match = re.match(r"^/(?:mono|singlemarket|only|market)\b(.*)", text, re.IGNORECASE)
        if mono_match:
            rest = (mono_match.group(1) or "").strip()
            if not rest:
                self.handle_wizard_mono_picker(chat_id)
                return

            horizon = TimeHorizonService.normalize_horizon(rest)
            odds_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:odd|odds|x)\b", rest, re.IGNORECASE)
            clean_q = rest
            if odds_m:
                val = float(odds_m.group(1))
                clean_q = clean_q[:odds_m.start()] + " " + clean_q[odds_m.end():]
            else:
                num_m = list(re.finditer(r"\b(\d+(?:\.\d+)?)\b", rest))
                if num_m:
                    last_num = num_m[-1]
                    val = float(last_num.group(1))
                    clean_q = clean_q[:last_num.start()] + " " + clean_q[last_num.end():]
                else:
                    val = 10.0

            clean_q = re.sub(r"\b(?:today|tomorrow|weekend|ucl|midweek|for\s*that\s*day|just\s*for\s*today)\b", "", clean_q, flags=re.IGNORECASE).strip()
            if not clean_q:
                clean_q = "0.5_1h"

            self.handle_mono_command(chat_id, market_query=clean_q, target_odds=val, time_horizon=horizon)
            return

        # Dedicated Basketball Multiplier / Cushion Accumulator: /bball, /nba, /basketball
        # Examples: /bball 10 | /bball 10 midnight | /nba 10 | /nba | /bball 5 | /basketball 2
        bball_match = re.match(r"^/(?:bball|nba|basketball|hoops)\s*(\d+\.?\d*)?(.*)", text, re.IGNORECASE)
        if bball_match:
            val_str = bball_match.group(1)
            target_odds = float(val_str) if val_str else 2.0
            rest = (bball_match.group(2) or "").lower()
            slate = "MIDNIGHT" if ("nba" in text.lower() or any(k in rest for k in ["midnight", "night", "usa"])) else ("DAYTIME" if any(k in rest for k in ["day", "daytime", "euro"]) else "ALL")
            self.handle_basketball_command(chat_id, target_odds=target_odds, session_slate=slate)
            return

        # 3. /odds <target_odds> [num_tickets] OR multi-odds (e.g. /odds 5 10)
        odds_match = re.match(r"^/(?:odds|build|target)\s*(\d+\.?\d*)(.*)", text, re.IGNORECASE)
        if odds_match:
            val = float(odds_match.group(1))
            rest = (odds_match.group(2) or "").lower().strip()

            horizon = "TODAY"
            if "weekend" in rest:
                horizon = "WEEKEND"
            elif any(k in rest for k in ["ucl", "champions league", "midweek"]):
                horizon = "MIDWEEK_UCL"

            # Multi-target check: e.g. /odds 5 10 or /odds 5 and 10 or /odds 5, 10
            more_nums = [float(n) for n in re.findall(r"\b(\d+\.?\d*)\b", rest) if not any(k in rest for k in ["ticket", "variant", "slip", "weekend", "ucl"])]
            if more_nums:
                all_targets = [val] + more_nums
                self.handle_duo_command(chat_id, targets=all_targets)
                return

            is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip", " 2 "]) or rest.startswith("2")
            num_tickets = 2 if is_two else 1
            if num_tickets > 1:
                self.handle_duo_command(chat_id, targets=[val] * num_tickets)
            else:
                self.handle_odds_command(chat_id, val, num_tickets=1, time_horizon=horizon)
            return

        # Shortcuts: /2odds, /5odds, /10odds, /20odds, /1.5odds [num_tickets]
        shortcut_odds = re.match(r"^/(\d+\.?\d*)odds(.*)", text, re.IGNORECASE)
        if shortcut_odds:
            val = float(shortcut_odds.group(1))
            rest = (shortcut_odds.group(2) or "").lower().strip()

            horizon = "TODAY"
            if "weekend" in rest:
                horizon = "WEEKEND"
            elif any(k in rest for k in ["ucl", "champions league", "midweek"]):
                horizon = "MIDWEEK_UCL"

            more_nums = [float(n) for n in re.findall(r"\b(\d+\.?\d*)\b", rest) if not any(k in rest for k in ["ticket", "variant", "slip", "weekend", "ucl"])]
            if more_nums:
                all_targets = [val] + more_nums
                self.handle_duo_command(chat_id, targets=all_targets)
                return
            is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip", " 2 "]) or rest.startswith("2")
            num_tickets = 2 if is_two else 1
            if num_tickets > 1:
                self.handle_duo_command(chat_id, targets=[val] * num_tickets)
            else:
                self.handle_odds_command(chat_id, val, num_tickets=1, time_horizon=horizon)
            return

        # 4. /games <count> [num_tickets]
        games_match = re.match(r"^/(?:games|matches)\s*(\d+)(.*)", text, re.IGNORECASE)
        if games_match:
            cnt = int(games_match.group(1))
            rest = (games_match.group(2) or "").lower().strip()
            is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip", " 2 "]) or rest.startswith("2")
            num_tickets = 2 if is_two else 1
            self.handle_games_command(chat_id, cnt, num_tickets=num_tickets)
            return

        # 5. /portfolio (or alias /split, /permute, /distribute): Multi-ticket investment portfolio
        # Examples: /portfolio CODE | /portfolio CODE 2x10 | /portfolio CODE 2x5 | /portfolio CODE 5 and 10 | /portfolio CODE filtered
        port_match = re.match(r"^/(?:portfolio|split|permute|distribute)\s+([A-Za-z0-9]+)(.*)", text, re.IGNORECASE)
        if port_match:
            code = port_match.group(1).upper()
            rest = port_match.group(2).lower()
            if ("5" in rest and "10" in rest) or any(k in rest for k in ["duo", "combo", "dual", "twin", "5and10", "10and5", "5n10"]):
                target_port = "2_SLIPS"
            elif "2x10" in rest or "2x 10" in rest or "10x" in rest or "10 odds" in rest:
                target_port = "2X_10ODDS"
            elif "2x5" in rest or "2x 5" in rest or "5x" in rest or "5 odds" in rest:
                target_port = "2X_5ODDS"
            elif "trio" in rest or "3" in rest:
                target_port = "TRIO"
            elif any(k in rest for k in ["single", "core", "1x"]):
                target_port = "SINGLE_5ODDS"
            elif "4" in rest:
                target_port = "4_SLIPS"
            else:
                target_port = "2_SLIPS" if any(k in rest for k in ["2", "two"]) else "4_SLIPS"

            filter_r = "unfiltered" if any(k in rest for k in ["raw", "unfiltered", "all"]) else "filtered"
            self.handle_portfolio_command(chat_id, code=code, target_portfolio=target_port, filter_risky=filter_r)
            return

        # 5a. /remove (or alias /trim): Risk purge preserving original picks as-is
        # Examples: /remove CODE 5 and 10 | /remove CODE duo | /remove D99K41 15 games 2 tickets | /remove D99K41
        remove_match = re.match(r"^/?(?:remove|trim)\s+([A-Za-z0-9]+)(.*)", text, re.IGNORECASE)
        if remove_match:
            code = remove_match.group(1).upper()
            rest = remove_match.group(2).lower()

            # Simultaneous 5 odds + 10 odds duo request
            if ("5" in rest and "10" in rest) or any(k in rest for k in ["duo", "combo", "dual", "twin", "5and10", "10and5", "5n10"]):
                self.handle_portfolio_command(chat_id, code=code, target_portfolio="2_SLIPS", filter_risky="filtered")
                return

            # Multi-ticket pattern with odds: e.g. "2x 10 odds", "2x10", "2 * 10 odds", "2 tickets of 10 odds"
            multi_odds_m = re.search(r"(\d+)\s*(?:x|\*|tickets?|slips?|variants?)\s*(?:of\s*)?(\d+(?:\.\d+)?)\s*(?:odd|odds)?\b", rest)
            multi_games_m = re.search(r"(\d+)\s*(?:x|\*|tickets?|slips?|variants?)\s*(?:of\s*)?(\d+)\s*(?:game|games|leg|legs|match|matches)\b", rest)

            if multi_odds_m:
                num_tickets = max(1, min(4, int(multi_odds_m.group(1))))
                target_mode = "ODDS"
                target_val = float(multi_odds_m.group(2))
            elif multi_games_m:
                num_tickets = max(1, min(4, int(multi_games_m.group(1))))
                target_mode = "GAMES"
                target_val = float(multi_games_m.group(2))
            else:
                is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip"]) or rest.strip().startswith("2x") or rest.strip().startswith("2 ")
                num_tickets = 2 if is_two else 1

                odds_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:odd|odds)\b", rest)
                if not odds_m:
                    x_m = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*x\b", rest)
                    if x_m and float(x_m.group(1)) > 2.0:
                        odds_m = x_m

                games_m = re.search(r"(\d+)\s*(?:game|games|leg|legs|match|matches)\b", rest)

                if odds_m:
                    target_mode = "ODDS"
                    target_val = float(odds_m.group(1))
                elif games_m:
                    target_mode = "GAMES"
                    target_val = float(games_m.group(1))
                else:
                    target_mode = "GAMES"
                    target_val = 15.0

            self.handle_remove_command(
                chat_id=chat_id,
                code=code,
                mode="REMOVE",
                target_mode=target_mode,
                target_val=target_val,
                num_tickets=num_tickets
            )
            return

        # 5b. /edit (or alias /reedit, /upgrade): Market upgrade to verified SportyBet safety markets
        # Examples: /edit CODE 5 and 10 | /edit CODE duo | /edit D99K41 15 games 2 tickets | /edit D99K41
        edit_match = re.match(r"^/?(?:edit|reedit|upgrade)\s+([A-Za-z0-9]+)(.*)", text, re.IGNORECASE)
        if edit_match:
            code = edit_match.group(1).upper()
            rest = edit_match.group(2).lower()

            # Simultaneous 5 odds + 10 odds duo request
            if ("5" in rest and "10" in rest) or any(k in rest for k in ["duo", "combo", "dual", "twin", "5and10", "10and5", "5n10"]):
                self.handle_portfolio_command(chat_id, code=code, target_portfolio="2_SLIPS", filter_risky="filtered")
                return

            multi_odds_m = re.search(r"(\d+)\s*(?:x|\*|tickets?|slips?|variants?)\s*(?:of\s*)?(\d+(?:\.\d+)?)\s*(?:odd|odds)?\b", rest)
            multi_games_m = re.search(r"(\d+)\s*(?:x|\*|tickets?|slips?|variants?)\s*(?:of\s*)?(\d+)\s*(?:game|games|leg|legs|match|matches)\b", rest)

            if multi_odds_m:
                num_tickets = max(1, min(4, int(multi_odds_m.group(1))))
                target_mode = "ODDS"
                target_val = float(multi_odds_m.group(2))
            elif multi_games_m:
                num_tickets = max(1, min(4, int(multi_games_m.group(1))))
                target_mode = "GAMES"
                target_val = float(multi_games_m.group(2))
            else:
                is_two = any(k in rest for k in ["2 ticket", "2 variant", "2 slip", "two ticket", "two variant", "two slip"]) or rest.strip().startswith("2x") or rest.strip().startswith("2 ")
                num_tickets = 2 if is_two else 1

                odds_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:odd|odds)\b", rest)
                if not odds_m:
                    x_m = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*x\b", rest)
                    if x_m and float(x_m.group(1)) > 2.0:
                        odds_m = x_m

                games_m = re.search(r"(\d+)\s*(?:game|games|leg|legs|match|matches)\b", rest)

                if odds_m:
                    target_mode = "ODDS"
                    target_val = float(odds_m.group(1))
                elif games_m:
                    target_mode = "GAMES"
                    target_val = float(games_m.group(1))
                else:
                    target_mode = "GAMES"
                    target_val = 15.0

            self.handle_edit_command(
                chat_id=chat_id,
                code=code,
                mode="EDIT",
                target_mode=target_mode,
                target_val=target_val,
                num_tickets=num_tickets
            )
            return

        # 6. Check if text contains a SportyBet share link or booking code
        # e.g., https://www.sportybet.com/ng/?shareCode=GH7AKP or GH7AKP
        share_code_url_match = re.search(r"shareCode=([A-Za-z0-9]{4,10})", text, re.IGNORECASE)
        if share_code_url_match:
            found_code = share_code_url_match.group(1).upper()
            self.handle_raw_code_detected(chat_id, found_code)
            return

        # Standalone booking code: 5-8 alphanumeric uppercase characters
        clean_text = text.strip().upper()
        if re.match(r"^[A-Z0-9]{5,8}$", clean_text) and not clean_text.startswith("/"):
            self.handle_raw_code_detected(chat_id, clean_text)
            return

        # 7. Conversational Natural Language Routing via Gemini Tactical Scout
        try:
            from app.services.gemini_scout_service import gemini_scout_service

            logger.info(f"[TelegramBot] Routing free-form message to Gemini Tactical Scout: '{text[:80]}'")
            gemini_scout_service.route_conversational_message(self, chat_id, text)
            return
        except Exception as e:
            logger.warning(f"[TelegramBot] Error routing conversational message via GeminiScout: {e}")
            self.send_message(
                chat_id,
                "💡 <b>Command Not Recognized</b>\n\n"
                "Use <code>/help</code> to view available commands, or paste any SportyBet booking code (e.g. <code>GH7AKP</code>) to trim it."
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Long-Polling Daemon Loop & Command Registration
    # ─────────────────────────────────────────────────────────────────────────

    def register_bot_commands(self):
        """
        Registers the bot commands and persistent Chat Menu button with Telegram Bot API.
        Enables the native command modal popup when clicking [Menu] or typing '/'.
        """
        commands = [
            {"command": "start", "description": "Show main menu & quick action buttons"},
            {"command": "build", "description": "Interactive 3-Step Tap-to-Build Wizard"},
            {"command": "duo", "description": "1x 5.0x + 1x 10.0x simultaneous slips (Zero Overlap)"},
            {"command": "hybrid", "description": "Goal Kicks + Offsides synergy slip (/hybrid 10, /props 10)"},
            {"command": "goalkicks", "description": "Dedicated Under Goal Kicks slip (/goalkicks 10, /gk 5)"},
            {"command": "offsides", "description": "Dedicated Over/Under Offsides slip (/offsides 8, /offs 10)"},
            {"command": "mono", "description": "Single-market dynamic slips (/mono 0.5 1h 10, /mono btts 5)"},
            {"command": "bball", "description": "Basketball cushion slips (/bball 2, /bball 10 midnight)"},
            {"command": "nba", "description": "Midnight NBA slips (/nba 2, /nba 10)"},
            {"command": "odds", "description": "Target odds (/odds 1.5, /odds 5, /odds 10)"},
            {"command": "portfolio", "description": "Split mega slip into 4 or 2 diversified tickets"},
            {"command": "rollover", "description": "Generate today's 1.50x Banker Rollover slip (2–3 legs)"},
            {"command": "weekend", "description": "Weekend multi-league slips (/weekend 50)"},
            {"command": "ucl", "description": "Midweek European cup slips (/ucl 25)"},
            {"command": "remove", "description": "Purge risky legs as-is (/remove CODE)"},
            {"command": "edit", "description": "Upgrade to safe SportyBet markets (/edit CODE)"},
            {"command": "auto", "description": "Daily 10 AM VIP Automation status & toggles"},
            {"command": "dispatch", "description": "Dispatch today's daily slips now"},
            {"command": "games", "description": "Top matches (/games 15 or /games 15 2 tickets)"},
            {"command": "schedule", "description": "Configure 10 AM dispatch time & active days"},
            {"command": "help", "description": "Help guide & full usage manual"},
        ]
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(f"{self.base_url}/setMyCommands", json={"commands": commands})
                client.post(f"{self.base_url}/setChatMenuButton", json={"menu_button": {"type": "commands"}})
            logger.info("[TelegramBot] Registered bot commands and Chat Menu Button successfully.")
        except Exception as e:
            logger.warning(f"[TelegramBot] Could not register bot commands: {e}")

    def poll_updates(self):
        """Infinite polling loop for Telegram updates."""
        logger.info("[TelegramBot] Polling loop started successfully.")

        # Ensure no hanging webhook conflicts
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(f"{self.base_url}/deleteWebhook", json={"drop_pending_updates": False})
        except Exception:
            pass

        # Register bot commands and enable persistent native Menu button
        try:
            self.register_bot_commands()
        except Exception:
            pass

        while self._running:
            url = f"{self.base_url}/getUpdates"
            params = {
                "offset": self._last_update_id + 1,
                "timeout": 20,
                "allowed_updates": json.dumps(["message", "callback_query", "edited_message"])
            }

            try:
                with httpx.Client(timeout=30.0) as client:
                    resp = client.get(url, params=params)
                    if resp.status_code == 200:
                        data = resp.json()
                        updates = data.get("result", [])
                        for update in updates:
                            uid = update.get("update_id", 0)
                            # Strictly skip any duplicate or already-processed update IDs
                            if uid <= self._last_update_id:
                                continue
                            self._last_update_id = uid

                            if "message" in update:
                                try:
                                    threading.Thread(
                                        target=self.process_message,
                                        args=(update["message"],),
                                        daemon=True
                                    ).start()
                                except Exception as me:
                                    logger.error(f"[TelegramBot] Error dispatching message thread: {me}", exc_info=True)

                            elif "callback_query" in update:
                                cq = update["callback_query"]
                                try:
                                    cq_id = cq.get("id")
                                    if cq_id:
                                        self.answer_callback_query(cq_id)
                                    threading.Thread(
                                        target=self.handle_callback_query,
                                        args=(cq,),
                                        daemon=True
                                    ).start()
                                except Exception as ce:
                                    logger.error(f"[TelegramBot] Error dispatching callback thread: {ce}", exc_info=True)

                    elif resp.status_code == 409:
                        # Temporary conflict during PM2 restart or overlapping connection
                        logger.info("[TelegramBot] Polling connection conflict (HTTP 409). Backing off 5s for previous session to release...")
                        time.sleep(5.0)
                    elif resp.status_code in (401, 404):
                        logger.error(f"[TelegramBot] Invalid token or bot not found ({resp.status_code}). Polling halted.")
                        break
                    else:
                        logger.warning(f"[TelegramBot] getUpdates returned HTTP {resp.status_code}")
                        time.sleep(2.0)
            except (httpx.ReadTimeout, httpx.ConnectTimeout):
                # Normal for long-polling timeout
                continue
            except Exception as e:
                logger.warning(f"[TelegramBot] Polling loop exception: {e}")
                time.sleep(3.0)

        logger.info("[TelegramBot] Polling loop ended.")

    def start(self, force: bool = False):
        """Starts the bot in a background thread with cross-process lock protection."""
        from pathlib import Path
        from dotenv import load_dotenv

        root_dir = Path(__file__).resolve().parent.parent.parent.parent
        backend_dir = Path(__file__).resolve().parent.parent.parent
        for p in [backend_dir / ".env", root_dir / ".env"]:
            if p.exists():
                load_dotenv(p, override=True)

        run_bot_env = os.getenv("RUN_TELEGRAM_BOT", "true").strip().lower()
        if not force and run_bot_env in ("false", "0", "no", "disabled"):
            self._status_reason = f"Disabled by RUN_TELEGRAM_BOT={run_bot_env}"
            print(f"[TelegramBot] RUN_TELEGRAM_BOT is '{run_bot_env}' in environment. Polling worker disabled.")
            return

        if self._running:
            self._status_reason = "Already running"
            print("[TelegramBot] Bot is already running in this process.")
            return

        # Ensure only 1 worker process on the server runs the Telegram bot poller
        if not force and not self._acquire_process_lock():
            self._status_reason = "Lock held by another process or /tmp/statiq_telegram_bot.lock"
            print("[TelegramBot] Another worker process holds the polling lock. Skipping duplicate poller instance.")
            return

        self._running = True
        self._status_reason = "Polling active"
        self._thread = threading.Thread(target=self.poll_updates, name="StatIQTelegramBotWorker", daemon=True)
        self._thread.start()
        print(f"[TelegramBot] Background worker spawned and polling active for @StatIQbot.")

    def stop(self):
        """Stops the bot background worker and releases cross-process lock."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
            logger.info("[TelegramBot] Bot worker stopped.")
        if self._lock_file:
            try:
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass
                self._lock_file.close()
                self._lock_file = None
            except Exception:
                pass


# Global Singleton Instance
statiq_telegram_bot = StatIQTelegramBot()
telegram_bot = statiq_telegram_bot
