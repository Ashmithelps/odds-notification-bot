"""
Lotus Cricket Odds Alert Bot — v3
Uses Lotus's real internal API (cache.pole222.com) directly.
No scraping, no browser — pure JSON, updates every 5 seconds.
"""

import asyncio
import re
import json
import logging
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

import requests
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ConversationHandler, filters, ContextTypes
)

# ─────────────────────────────────────────────
#  CONFIG — edit only these
# ─────────────────────────────────────────────

TELEGRAM_BOT_TOKEN = "8255853438:AAGIBPlpIme_kRjRfXLw9sIt3DmTDRrTp1s"
CHECK_INTERVAL     = 5   # seconds

# Base API — the same pattern Lotus uses for every match
# Sport IDs: 4 = Cricket, 1 = Football, 2 = Tennis
BASE_API = "https://cache.pole222.com/api/public/match-center/score/v3"

# List all live cricket match IDs here (find them from the URL when you open a match on Lotus)
# The bot will search across ALL of these for the team you type
# Update this list before each match you want to watch
LIVE_MATCH_IDS = [
    35445130,   # ← example, replace with today's match IDs
]

SPORT_ID = 4  # Cricket

# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)

# Conversation states
ASK_MATCH_ID, ASK_TEAM, ASK_TRADE_TYPE, ASK_TARGET_LAY, ASK_TARGET_BACK, ASK_BUDGET, MONITORING = range(7)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://lotusbook.io/",
    "Origin": "https://lotusbook.io",
}

# ─────────────────────────────────────────────
#  API CLIENT
# ─────────────────────────────────────────────

class LotusAPI:

    def fetch_match(self, match_id: int) -> Optional[dict]:
        url = f"{BASE_API}/{SPORT_ID}/{match_id}"
        try:
            r = requests.get(url, headers=HEADERS, timeout=8)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.warning(f"API error for match {match_id}: {e}")
            return None

    def get_all_runners(self, match_id: int) -> list[dict]:
        """
        Returns a flat list of all runners (teams/players) with their back/lay odds.
        Handles multiple possible JSON structures from Betfair-clone APIs.
        """
        data = self.fetch_match(match_id)
        if not data:
            return []

        runners = []

        # Try structure 1: data.markets[].runners[]
        markets = (
            data.get("markets") or
            data.get("data", {}).get("markets") or
            data.get("result", {}).get("markets") or
            []
        )
        for market in markets:
            for runner in market.get("runners") or market.get("selections") or []:
                back, lay = self._extract_back_lay(runner)
                name = (
                    runner.get("runnerName") or
                    runner.get("name") or
                    runner.get("selectionName") or
                    runner.get("team") or ""
                )
                if name:
                    runners.append({
                        "name": name,
                        "back": back,
                        "lay": lay,
                        "market": market.get("marketName") or market.get("name") or "Match Odds"
                    })

        # Try structure 2: data.runners[] directly
        if not runners:
            for runner in data.get("runners") or data.get("selections") or []:
                back, lay = self._extract_back_lay(runner)
                name = runner.get("runnerName") or runner.get("name") or runner.get("selectionName") or ""
                if name:
                    runners.append({"name": name, "back": back, "lay": lay, "market": "Match Odds"})

        # Try structure 3: data.odds[] or data.teams[]
        if not runners:
            for item in data.get("odds") or data.get("teams") or []:
                back = float(item.get("back") or item.get("backOdds") or item.get("b") or 0)
                lay  = float(item.get("lay")  or item.get("layOdds")  or item.get("l") or 0)
                name = item.get("name") or item.get("team") or item.get("teamName") or ""
                if name:
                    runners.append({"name": name, "back": back, "lay": lay, "market": "Match Odds"})

        # Try structure 4: deeply nested — flatten everything
        if not runners:
            runners = self._deep_extract(data)

        log.info(f"Found {len(runners)} runners for match {match_id}")
        for r in runners:
            log.info(f"  {r['name']:30s}  Back: {r['back']}  Lay: {r['lay']}")

        return runners

    def _extract_back_lay(self, runner: dict) -> tuple[float, float]:
        """Extract best back and lay price from a runner object."""
        back = lay = 0.0

        # Pattern 1: runner.ex.availableToBack[0].price
        ex = runner.get("ex") or runner.get("exchange") or {}
        atb = ex.get("availableToBack") or ex.get("back") or []
        atl = ex.get("availableToLay")  or ex.get("lay")  or []
        if atb: back = float(atb[0].get("price") or atb[0].get("odds") or atb[0] or 0)
        if atl: lay  = float(atl[0].get("price") or atl[0].get("odds") or atl[0] or 0)

        # Pattern 2: runner.back / runner.lay directly
        if not back: back = float(runner.get("back") or runner.get("backPrice") or runner.get("b1") or 0)
        if not lay:  lay  = float(runner.get("lay")  or runner.get("layPrice")  or runner.get("l1") or 0)

        # Pattern 3: runner.prices.back
        prices = runner.get("prices") or {}
        if not back: back = float(prices.get("back") or prices.get("backOdds") or 0)
        if not lay:  lay  = float(prices.get("lay")  or prices.get("layOdds")  or 0)

        return round(back, 2), round(lay, 2)

    def _deep_extract(self, obj, depth=0) -> list[dict]:
        """Recursively hunt for runner-like objects anywhere in the JSON."""
        results = []
        if depth > 6 or not isinstance(obj, (dict, list)):
            return results

        if isinstance(obj, list):
            for item in obj:
                results.extend(self._deep_extract(item, depth+1))
        elif isinstance(obj, dict):
            name_keys = {"runnerName", "selectionName", "name", "teamName", "team"}
            has_name = bool(name_keys & set(obj.keys()))
            has_odds = bool({"back","lay","ex","exchange","prices","backPrice","layPrice"} & set(obj.keys()))
            if has_name and has_odds:
                back, lay = self._extract_back_lay(obj)
                name = next((obj[k] for k in name_keys if obj.get(k)), "")
                if name:
                    results.append({"name": str(name), "back": back, "lay": lay, "market": "Match Odds"})
            else:
                for v in obj.values():
                    results.extend(self._deep_extract(v, depth+1))
        return results

    def get_match_info(self, match_id: int) -> Optional[dict]:
        """Get basic match info — home team, away team, event name."""
        data = self.fetch_match(match_id)
        if not data:
            return None
        event = (
            data.get("event") or
            data.get("match") or
            data.get("data", {}).get("event") or
            data.get("result", {}).get("event") or
            data or {}
        )
        return {
            "name": event.get("name") or event.get("eventName") or event.get("matchName") or f"Match {match_id}",
            "home": event.get("homeTeam") or event.get("home") or "",
            "away": event.get("awayTeam") or event.get("away") or "",
            "status": event.get("status") or event.get("matchStatus") or "live",
        }

    # ── Fuzzy matching ──────────────────────────────────────

    def _fuzzy_score(self, user_input: str, site_name: str) -> float:
        a = user_input.lower().strip()
        b = site_name.lower().strip()
        if a in b or b in a:                         return 0.95
        initials = "".join(w[0] for w in b.split())
        if a == initials:                            return 0.90
        user_words = a.split()
        if all(w in b for w in user_words):          return 0.85
        ignore = {"the","and","vs","v","fc","cc","sc","xi","a","of"}
        key = [w for w in user_words if w not in ignore and len(w) > 2]
        if key:
            ratio = sum(1 for w in key if w in b) / len(key)
            if ratio >= 0.5: return 0.70 + ratio * 0.15
        return SequenceMatcher(None, a, b).ratio()

    def find_team(self, user_input: str, runners: list[dict]) -> Optional[dict]:
        if not runners:
            return None
        scored = [(r, self._fuzzy_score(user_input, r["name"])) for r in runners]
        scored.sort(key=lambda x: x[1], reverse=True)
        log.info("Fuzzy scores:")
        for r, s in scored[:4]:
            log.info(f"  {s:.2f}  {r['name']}")
        best, score = scored[0]
        return best if score >= 0.60 else None


api = LotusAPI()


# ─────────────────────────────────────────────
#  STAKE CALCULATOR
# ─────────────────────────────────────────────

def calc_lay(stake, odds):
    liability = round(stake * (odds - 1), 2)
    return {"stake": stake, "liability": liability, "win": stake, "lose": liability}

def calc_back(stake, odds):
    profit = round(stake * (odds - 1), 2)
    return {"stake": stake, "win": profit, "lose": stake}

def calc_green_book(lay_stake, lay_odds, back_odds):
    bs = round((lay_stake * lay_odds) / back_odds, 2)
    pw = round(bs * (back_odds - 1) - lay_stake * (lay_odds - 1), 2)
    pl = round(lay_stake - bs, 2)
    return {"back_stake": bs, "profit_win": pw, "profit_lose": pl, "is_green": pw > 0 and pl > 0}


def build_alert(ud, back, lay, trigger):
    budget     = ud["budget"]
    team       = ud["team_display"]
    trade_type = ud["trade_type"]
    ts         = datetime.now().strftime("%d %b %Y  %H:%M:%S")
    lines = [
        f"🚨 *ODDS ALERT — {team}*",
        f"⏱ {ts}",
        f"",
        f"📊 *Live Odds:*",
        f"  • Back: `{back}`",
        f"  • Lay:  `{lay}`",
        f"",
    ]
    stake = round(budget * 0.30)

    if trade_type == "lay_first":
        if trigger == "LAY":
            lc = calc_lay(stake, lay)
            lines += [
                f"🔴 *LAY entry triggered!*",
                f"",
                f"💰 *Stake advice (30% of ₹{budget}):*",
                f"  • Accept backer stake: `₹{lc['stake']}`",
                f"  • Your liability: `₹{lc['liability']}`",
                f"  • Win if team LOSES: `+₹{lc['win']}`",
                f"  • Lose if team WINS: `-₹{lc['lose']}`",
                f"",
                f"⏳ Now wait for back ≥ `{ud.get('target_back','?')}` to lock green profit.",
            ]
        else:
            lay_o = ud.get("target_lay", lay)
            gb = calc_green_book(stake, lay_o, back)
            ok = "✅ SURESHOT — profit on both outcomes!" if gb["is_green"] else "⚠️ Not fully green yet"
            lines += [
                f"🟢 *BACK exit triggered!* Lock your profit now.",
                f"",
                f"💰 *Green book (based on ₹{stake} lay stake):*",
                f"  • Back stake to place: `₹{gb['back_stake']}`",
                f"  • Profit if team WINS:  `{'+'if gb['profit_win']>=0 else ''}₹{gb['profit_win']}`",
                f"  • Profit if team LOSES: `{'+'if gb['profit_lose']>=0 else ''}₹{gb['profit_lose']}`",
                f"",
                f"  {ok}",
            ]
    elif trade_type == "back_first":
        bc = calc_back(stake, back)
        lines += [
            f"🟢 *BACK entry triggered!*",
            f"",
            f"💰 *Stake advice (30% of ₹{budget}):*",
            f"  • Back stake: `₹{bc['stake']}`",
            f"  • Win if team WINS: `+₹{bc['win']}`",
            f"  • Lose if team LOSES: `-₹{bc['lose']}`",
        ]
    elif trade_type == "lay_only":
        lc = calc_lay(stake, lay)
        lines += [
            f"🔴 *LAY entry triggered!*",
            f"",
            f"💰 *Stake advice (30% of ₹{budget}):*",
            f"  • Accept backer stake: `₹{lc['stake']}`",
            f"  • Your liability: `₹{lc['liability']}`",
            f"  • Win if team LOSES: `+₹{lc['win']}`",
            f"  • Lose if team WINS: `-₹{lc['lose']}`",
        ]

    lines += ["", "⚡ Open Lotus and act fast!", "", "_/stop to stop | /start for new alert_"]
    return "\n".join(lines)


# ─────────────────────────────────────────────
#  CONVERSATION HANDLERS
# ─────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.clear()
    await update.message.reply_text(
        "👋 *Lotus Odds Alert Bot*\n\n"
        "I use Lotus's live API directly — no scraping, real-time odds.\n\n"
        "📌 *Step 1:* Open any live cricket match on Lotus\n"
        "📌 *Step 2:* Copy the match ID from the URL\n\n"
        "For example, if the URL is:\n"
        "`lotusbook.io/cricket/.../35445130`\n"
        "The match ID is `35445130`\n\n"
        "Send me the *match ID* now:",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove()
    )
    return ASK_MATCH_ID


async def ask_match_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()

    # Extract digits from whatever they paste (full URL or just ID)
    digits = re.findall(r"\d{6,}", text)
    if not digits:
        await update.message.reply_text(
            "❌ Couldn't find a match ID. Paste the full URL or just the number, e.g. `35445130`",
            parse_mode="Markdown"
        )
        return ASK_MATCH_ID

    match_id = int(digits[-1])
    ctx.user_data["match_id"] = match_id

    await update.message.reply_text(f"🔍 Fetching live odds for match `{match_id}`...", parse_mode="Markdown")

    runners = api.get_all_runners(match_id)

    if not runners:
        await update.message.reply_text(
            f"❌ No odds found for match `{match_id}`.\n\n"
            f"Possible reasons:\n"
            f"• Match hasn't started yet\n"
            f"• Wrong match ID\n"
            f"• Market not open yet\n\n"
            f"Try again with a different match ID:",
            parse_mode="Markdown"
        )
        return ASK_MATCH_ID

    # Show available runners
    ctx.user_data["runners_cache"] = runners
    lines = ["✅ *Live runners found:*\n"]
    for r in runners:
        b = r["back"] or "—"
        l = r["lay"]  or "—"
        lines.append(f"  🏏 *{r['name']}*  |  Back: `{b}`  Lay: `{l}`")

    lines.append("\nWhich team do you want to monitor?\nType the name (or abbreviation like `LSG`, `MI`):")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    return ASK_TEAM


async def ask_team(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    user_input = update.message.text.strip()
    runners    = ctx.user_data.get("runners_cache", [])
    match_id   = ctx.user_data["match_id"]

    # Refresh runners if cache is empty
    if not runners:
        runners = api.get_all_runners(match_id)
        ctx.user_data["runners_cache"] = runners

    matched = api.find_team(user_input, runners)

    if matched:
        ctx.user_data["team_key"]     = matched["name"]
        ctx.user_data["team_display"] = matched["name"]

        keyboard = [
            ["🔄 Lay first → Back later (Trading)"],
            ["📈 Back first only"],
            ["📉 Lay only"],
        ]
        await update.message.reply_text(
            f"✅ Matched: *{matched['name']}*\n"
            f"📊 Current — Back: `{matched['back']}` | Lay: `{matched['lay']}`\n\n"
            f"What's your *trading strategy?*",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        )
        return ASK_TRADE_TYPE
    else:
        names = "\n".join(f"  • `{r['name']}`" for r in runners)
        await update.message.reply_text(
            f"❌ No match for *{user_input}*.\n\n"
            f"Available runners:\n{names}\n\n"
            f"Try again:",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove()
        )
        return ASK_TEAM


async def ask_trade_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if "Lay first" in text:   ctx.user_data["trade_type"] = "lay_first"
    elif "Back first" in text: ctx.user_data["trade_type"] = "back_first"
    else:                      ctx.user_data["trade_type"] = "lay_only"

    t = ctx.user_data["trade_type"]
    if t in ("lay_first", "lay_only"):
        await update.message.reply_text(
            "📉 What LAY odds do you want to enter at?\n_(e.g. `1.70`)_",
            parse_mode="Markdown", reply_markup=ReplyKeyboardRemove()
        )
        return ASK_TARGET_LAY
    else:
        await update.message.reply_text(
            "📈 What BACK odds do you want to enter at?\n_(e.g. `2.00`)_",
            parse_mode="Markdown", reply_markup=ReplyKeyboardRemove()
        )
        return ASK_TARGET_BACK


async def ask_target_lay(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["target_lay"] = float(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Enter a number like `1.70`", parse_mode="Markdown")
        return ASK_TARGET_LAY

    if ctx.user_data["trade_type"] == "lay_first":
        await update.message.reply_text(
            f"✅ Lay target: `{ctx.user_data['target_lay']}`\n\n"
            f"Now what BACK odds to exit/lock profit?\n_(e.g. `2.00`)_",
            parse_mode="Markdown"
        )
        return ASK_TARGET_BACK
    else:
        await update.message.reply_text(
            f"✅ Lay target: `{ctx.user_data['target_lay']}`\n\n"
            f"Your total budget for this match? (₹)\n_(e.g. `300`)_",
            parse_mode="Markdown"
        )
        return ASK_BUDGET


async def ask_target_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["target_back"] = float(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Enter a number like `2.00`", parse_mode="Markdown")
        return ASK_TARGET_BACK

    await update.message.reply_text(
        f"✅ Back target: `{ctx.user_data['target_back']}`\n\n"
        f"Your total budget for this match? (₹)\n_(e.g. `300`)_",
        parse_mode="Markdown"
    )
    return ASK_BUDGET


async def ask_budget(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["budget"] = float(update.message.text.strip().replace("₹","").replace(",",""))
    except ValueError:
        await update.message.reply_text("❌ Enter a number like `300`", parse_mode="Markdown")
        return ASK_BUDGET

    ud = ctx.user_data
    ttype = {"lay_first": "Lay first → Back later", "back_first": "Back first", "lay_only": "Lay only"}

    await update.message.reply_text(
        f"✅ *All set! Monitoring started.*\n\n"
        f"🏏 Team: `{ud['team_display']}`\n"
        f"🔢 Match ID: `{ud['match_id']}`\n"
        f"📊 Strategy: {ttype.get(ud['trade_type'])}\n"
        f"📉 Lay target: `{ud.get('target_lay','—')}`\n"
        f"📈 Back target: `{ud.get('target_back','—')}`\n"
        f"💰 Budget: `₹{ud['budget']}`\n\n"
        f"🔄 Checking every {CHECK_INTERVAL}s via Lotus API\n"
        f"_/stop to cancel | /status to check now_",
        parse_mode="Markdown"
    )

    ud["monitoring"]    = True
    ud["back_alerted"]  = False
    ud["lay_alerted"]   = False

    existing = ud.get("monitor_task")
    if existing: existing.cancel()

    task = asyncio.create_task(
        monitor_loop(ud, update.effective_chat.id, ctx.application)
    )
    ud["monitor_task"] = task
    return MONITORING


# ─────────────────────────────────────────────
#  MONITOR LOOP
# ─────────────────────────────────────────────

async def monitor_loop(ud, chat_id, app):
    ticks = 0
    while ud.get("monitoring"):
        try:
            runners  = api.get_all_runners(ud["match_id"])
            matched  = api.find_team(ud["team_key"], runners)

            if matched:
                back = matched["back"]
                lay  = matched["lay"]
                log.info(f"{ud['team_display']:25s}  Back: {back}  Lay: {lay}")

                t_back = ud.get("target_back", 99999)
                t_lay  = ud.get("target_lay",  0)
                ttype  = ud["trade_type"]

                if lay <= t_lay and not ud["lay_alerted"] and ttype in ("lay_first","lay_only"):
                    await app.bot.send_message(chat_id, build_alert(ud, back, lay, "LAY"), parse_mode="Markdown")
                    ud["lay_alerted"] = True

                if back >= t_back and not ud["back_alerted"] and ttype in ("lay_first","back_first"):
                    await app.bot.send_message(chat_id, build_alert(ud, back, lay, "BACK"), parse_mode="Markdown")
                    ud["back_alerted"] = True

                if lay  > t_lay  + 0.05: ud["lay_alerted"]  = False
                if back < t_back - 0.05: ud["back_alerted"] = False

                # 5-min alive ping
                ticks += 1
                if ticks % (300 // CHECK_INTERVAL) == 0:
                    await app.bot.send_message(
                        chat_id,
                        f"🤖 Watching *{ud['team_display']}* | Back: `{back}` | Lay: `{lay}` | {datetime.now().strftime('%H:%M')}",
                        parse_mode="Markdown"
                    )
            else:
                log.warning(f"Team not found in latest data for match {ud['match_id']}")

        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error(f"Monitor error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


# ─────────────────────────────────────────────
#  UTILITY COMMANDS
# ─────────────────────────────────────────────

async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["monitoring"] = False
    t = ctx.user_data.get("monitor_task")
    if t: t.cancel()
    await update.message.reply_text("🛑 Stopped. Send /start for a new alert.", parse_mode="Markdown")
    return ConversationHandler.END


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ud = ctx.user_data
    if not ud.get("monitoring"):
        await update.message.reply_text("No active monitoring. Send /start.")
        return
    runners = api.get_all_runners(ud["match_id"])
    m = api.find_team(ud["team_key"], runners)
    if m:
        await update.message.reply_text(
            f"📊 *Live now*\n🏏 {m['name']}\nBack: `{m['back']}` | Lay: `{m['lay']}`\n_{datetime.now().strftime('%H:%M:%S')}_",
            parse_mode="Markdown"
        )
    else:
        await update.message.reply_text("⚠️ Couldn't fetch odds right now.")


async def cmd_calc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args or []
    usage = (
        "Usage:\n"
        "`/calc lay <stake> <odds>` — liability + profit\n"
        "`/calc back <stake> <odds>` — profit if wins\n"
        "`/calc green <lay_stake> <lay_odds> <back_odds>` — lock profit\n\n"
        "Example: `/calc green 100 1.70 2.00`"
    )
    if len(args) < 3:
        await update.message.reply_text(usage, parse_mode="Markdown"); return
    try:
        mode = args[0].lower()
        if mode == "lay":
            r = calc_lay(float(args[1]), float(args[2]))
            await update.message.reply_text(
                f"📉 *Lay*\nStake accepted: `₹{r['stake']}`\nLiability: `₹{r['liability']}`\nWin if loses: `+₹{r['win']}`\nLose if wins: `-₹{r['lose']}`",
                parse_mode="Markdown")
        elif mode == "back":
            r = calc_back(float(args[1]), float(args[2]))
            await update.message.reply_text(
                f"📈 *Back*\nStake: `₹{r['stake']}`\nWin if wins: `+₹{r['win']}`\nLose if loses: `-₹{r['lose']}`",
                parse_mode="Markdown")
        elif mode == "green":
            r = calc_green_book(float(args[1]), float(args[2]), float(args[3]))
            ok = "✅ Sureshot profit!" if r["is_green"] else "⚠️ Not green yet"
            await update.message.reply_text(
                f"🟢 *Green Book*\nBack stake: `₹{r['back_stake']}`\nProfit if WINS: `{'+'if r['profit_win']>=0 else ''}₹{r['profit_win']}`\nProfit if LOSES: `{'+'if r['profit_lose']>=0 else ''}₹{r['profit_lose']}`\n\n{ok}",
                parse_mode="Markdown")
        else:
            await update.message.reply_text(usage, parse_mode="Markdown")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}\n\n{usage}", parse_mode="Markdown")


async def cmd_debug(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Dump raw JSON from the API — useful to verify field names."""
    args = ctx.args or []
    match_id = int(args[0]) if args else ctx.user_data.get("match_id")
    if not match_id:
        await update.message.reply_text("Usage: `/debug <match_id>`", parse_mode="Markdown"); return
    data = api.fetch_match(match_id)
    if not data:
        await update.message.reply_text("❌ No data returned."); return
    snippet = json.dumps(data, indent=2)[:2000]
    await update.message.reply_text(f"```json\n{snippet}\n```", parse_mode="Markdown")


async def fallback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Send /start to set a new alert, /stop to stop, /status for live odds, /calc for calculations.")


# ─────────────────────────────────────────────
#  MAIN
# ─────────────────────────────────────────────

def main():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            ASK_MATCH_ID:    [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_match_id)],
            ASK_TEAM:        [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_team)],
            ASK_TRADE_TYPE:  [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_trade_type)],
            ASK_TARGET_LAY:  [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_target_lay)],
            ASK_TARGET_BACK: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_target_back)],
            ASK_BUDGET:      [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_budget)],
            MONITORING:      [MessageHandler(filters.TEXT & ~filters.COMMAND, fallback)],
        },
        fallbacks=[CommandHandler("stop", cmd_stop)],
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("stop",   cmd_stop))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("calc",   cmd_calc))
    app.add_handler(CommandHandler("debug",  cmd_debug))

    log.info("Bot started. Open Telegram and send /start")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()