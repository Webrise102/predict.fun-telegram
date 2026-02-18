import requests
import os
import html
import asyncio
from datetime import datetime, timedelta, date, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

load_dotenv()

BERLIN_TZ = ZoneInfo("Europe/Berlin")
UTC_TZ = ZoneInfo("UTC")


PREDICT_URL = "https://api.predict.fun/v1/account/activity"
PREDICT_MARKET_URL = "https://api.predict.fun/v1/markets/{id}"
PREDICT_ORDERS_URLS = [
    "https://api.predict.fun/v1/orders",
    "https://api.predict.fun/v1/account/orders",
    "https://api.predict.fun/v1/account/open-orders",
]

HEADERS = {
    "Authorization": f"Bearer {os.getenv('JWT')}",
    "x-api-key": os.getenv("API")
}

BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
RENDER_PORT = int(os.getenv("PORT", "10000"))
MARKET_NAME_CACHE = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return


def start_keepalive_server():
    def run_server():
        server = ThreadingHTTPServer(("0.0.0.0", RENDER_PORT), HealthHandler)
        print(f"HTTP server started on 0.0.0.0:{RENDER_PORT}")
        server.serve_forever()

    thread = Thread(target=run_server, daemon=True)
    thread.start()


def delete_webhook_if_needed():
    if not BOT_TOKEN:
        return
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook"
        requests.get(url, params={"drop_pending_updates": "true"}, timeout=20)
    except Exception as e:
        print(f"Webhook delete skipped: {e}")


def predict_get_json(url: str, params: dict | None = None):
    response = requests.get(
        url,
        headers=HEADERS,
        params=params,
        timeout=30
    )

    try:
        result = response.json()
    except ValueError:
        snippet = (response.text or "").strip().replace("\n", " ")
        if len(snippet) > 180:
            snippet = snippet[:180] + "..."
        raise Exception(
            f"API returned not JSON (HTTP {response.status_code}, "
            f"Content-Type: {response.headers.get('Content-Type', 'n/a')}): {snippet or '<empty>'}"
        )

    if not response.ok:
        message = result.get("message") if isinstance(result, dict) else None
        raise Exception(f"HTTP {response.status_code}: {message or result}")

    return result


def _to_float(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    if abs(number) >= 1e12:
        return number / 1e18
    return number


def _pick_first(order: dict, keys):
    for key in keys:
        value = order.get(key)
        if value not in (None, ""):
            return value
    return None


def _to_side_text(value):
    if value in ("BUY", "buy", "BID", "bid", 0, "0"):
        return "BUY"
    if value in ("SELL", "sell", "ASK", "ask", 1, "1"):
        return "SELL"
    return str(value).upper() if value not in (None, "") else "N/A"


def _extract_price(order: dict):
    direct_price = _to_float(
        _pick_first(
            order,
            ("price", "limitPrice", "orderPrice", "targetPrice", "rawPrice")
        )
    )
    if direct_price is not None:
        return direct_price

    maker_amount = _to_float(order.get("makerAmount"))
    taker_amount = _to_float(order.get("takerAmount"))
    if not maker_amount or not taker_amount:
        return None

    side = _to_side_text(order.get("side"))
    ratio_maker_taker = maker_amount / taker_amount
    ratio_taker_maker = taker_amount / maker_amount

    if side == "BUY":
        return ratio_maker_taker
    if side == "SELL":
        return ratio_taker_maker

    if 0 < ratio_maker_taker <= 1:
        return ratio_maker_taker
    if 0 < ratio_taker_maker <= 1:
        return ratio_taker_maker
    return ratio_maker_taker


def _get_market_name_by_id(market_id):
    if market_id is None:
        return None
    if market_id in MARKET_NAME_CACHE:
        return MARKET_NAME_CACHE[market_id]

    try:
        result = predict_get_json(PREDICT_MARKET_URL.format(id=market_id))
        data = result.get("data") if isinstance(result, dict) else {}
        if not isinstance(data, dict):
            data = {}
        event = data.get("event") if isinstance(data.get("event"), dict) else {}
        name = (
            data.get("question")
            or data.get("title")
            or data.get("question")
            or event.get("title")
            or event.get("name")
        )
        if name:
            MARKET_NAME_CACHE[market_id] = name
            return name
    except Exception:
        pass

    return None


def _extract_orders(result: dict):
    data = result.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("orders", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _extract_cursor(result: dict):
    if result.get("cursor"):
        return result["cursor"]
    data = result.get("data")
    if isinstance(data, dict) and data.get("cursor"):
        return data["cursor"]
    return None


def _is_limit_open_order(order: dict):
    order_type = str(
        order.get("type")
        or order.get("orderType")
        or order.get("kind")
        or ""
    ).upper()
    status = str(
        order.get("status")
        or order.get("state")
        or ""
    ).upper()

    if "MARKET" in order_type:
        return False
    if order_type and "LIMIT" not in order_type:
        return False
    if status in {"CANCELLED", "CANCELED", "FILLED", "EXECUTED", "CLOSED", "EXPIRED"}:
        return False
    return True


def fetch_open_limit_orders():
    errors = []

    for url in PREDICT_ORDERS_URLS:
        try:
            cursor = None
            collected = []

            while True:
                params = {}
                if cursor:
                    params["after"] = cursor

                result = predict_get_json(url, params=params)

                if not result.get("success"):
                    raise Exception(result)

                for order in _extract_orders(result):
                    if _is_limit_open_order(order):
                        collected.append(order)

                cursor = _extract_cursor(result)
                if cursor is None:
                    break

            return collected
        except Exception as e:
            errors.append(f"{url}: {e}")

    raise Exception("Couldn't get limit orders. " + " | ".join(errors))


def format_orders_message(orders):
    if not orders:
        return "You don't have any active limit orders."

    lines = [f"Active limit orders: {len(orders)}"]

    for idx, order in enumerate(orders[:25], start=1):
        nested_order = order.get("order") if isinstance(order.get("order"), dict) else {}
        merged = dict(nested_order)
        merged.update(order)

        order_id = (
            merged.get("id")
            or merged.get("orderId")
            or merged.get("hash")
            or "n/a"
        )
        side = _to_side_text(
            _pick_first(merged, ("side", "orderSide", "direction", "action"))
        )
        status = str(merged.get("status") or merged.get("state") or "").upper() or "N/A"
        price = _extract_price(merged) * 100
        amount = _to_float(
            _pick_first(
                merged,
                ("remainingAmount", "size", "amount", "quantity", "shares")
            )
        )
        market = merged.get("market") or {}
        event = market.get("event") or {}
        market_id = _pick_first(merged, ("marketId", "market_id", "market"))
        market_name_from_id = _get_market_name_by_id(market_id)
        market_name = (
            _pick_first(
                merged,
                (
                    "marketName",
                    "marketTitle",
                    "marketQuestion",
                    "question",
                    "title",
                    "eventTitle",
                    "outcomeName",
                    "outcome",
                    "tokenName",
                )
            )
            or market.get("name")
            or market.get("title")
            or market.get("question")
            or event.get("title")
            or event.get("question")
            or market_name_from_id
            or (f"market #{market_id}" if market_id is not None else "-")
        )

        price_text = f"{price:.1f}" if price is not None else "n/a"
        amount_text = f"{amount:.1f}" if amount is not None else "n/a"
        value = amount * price/100 if amount is not None and price is not None else None
        value_text = f"${value:.2f}" if value is not None else "n/a"

        lines.append(
            f"{idx}. <b>{html.escape(str(market_name))}</b>\n\n"
            f"{side} | {status}\n\n"
            f"Shares: {amount_text} | Price: {price_text}¢ | Value: {value_text}\n"
        )

    if len(orders) > 25:
        lines.append(f"... and {len(orders) - 25} order")

    return "\n".join(lines)

def get_last_tuesday_15():

    now = datetime.now(BERLIN_TZ)

    # weekday(): Monday=0, Tuesday=1
    days_since_tuesday = (now.weekday() - 1) % 7

    last_tuesday = now.date() - timedelta(days=days_since_tuesday)

    last_tuesday_15 = datetime.combine(
        last_tuesday,
        time(15, 0),
        BERLIN_TZ
    )

    # если сегодня вторник, но еще не 15:00 → берем прошлый вторник
    if now < last_tuesday_15:
        last_tuesday_15 -= timedelta(days=7)

    return last_tuesday_15.astimezone(UTC_TZ), now.astimezone(UTC_TZ)


def calculate_volume_dt(start_dt: datetime, end_dt: datetime):

    cursor = None
    total_volume = 0.0

    while True:

        params = {}
        if cursor:
            params["after"] = cursor

        result = predict_get_json(PREDICT_URL, params=params)

        if not result["success"]:
            raise Exception(result)

        for item in result["data"]:

            if item["name"] != "CREATE":
                continue

            created = datetime.fromisoformat(
                item["createdAt"].replace("Z", "+00:00")
            )

            if created < start_dt:
                return total_volume

            if created > end_dt:
                continue

            order = item["order"]
            if not order:
                continue

            amount = float(order["amount"]) / 1e18
            price = float(order["price"]) / 1e18

            total_volume += amount * price

        cursor = result["cursor"]

        if cursor is None:
            break

    return total_volume



# ===== расчет volume =====
def calculate_volume(date_from: date, date_to: date):

    start_date = datetime.combine(date_from, datetime.min.time())
    end_date = datetime.combine(date_to, datetime.min.time()) + timedelta(days=1)

    cursor = None
    total_volume = 0.0

    while True:

        params = {}
        if cursor:
            params["after"] = cursor

        result = predict_get_json(PREDICT_URL, params=params)

        if not result["success"]:
            raise Exception(result)

        for item in result["data"]:

            if item["name"] != "CREATE":
                continue

            created = datetime.fromisoformat(
                item["createdAt"].replace("Z", "")
            )

            # optimization: activity идет от новых к старым
            if created < start_date:
                return total_volume

            if created >= end_date:
                continue

            order = item["order"]

            if not order:
                continue

            amount = float(order["amount"]) / 1e18
            price = float(order["price"]) / 1e18

            total_volume += amount * price

        cursor = result["cursor"]

        if cursor is None:
            break

    return total_volume


# ===== helper =====
def parse_days_format(text: str):
    if text.endswith("d"):
        days = int(text[:-1])
        today = date.today()
        start = today - timedelta(days=days)
        return start, today
    return None, None


async def send_volume(update: Update, start: date, end: date):

    await update.message.reply_text("Counting volume...")

    volume = calculate_volume(start, end)

    await update.message.reply_text(
        f"Volume CREATE orders\n"
        f"{start} → {end}\n\n"
        f"${volume:.2f}"
    )


# ===== /volume =====
async def volume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        today = date.today()

        # нет аргументов
        if len(context.args) == 0:
            await update.message.reply_text(
                "Usage:\n"
                "/volume YYYY-MM-DD YYYY-MM-DD\n"
                "/volume YYYY-MM-DD\n"
                "/volume 7d\n"
                "/volume 30d"
            )
            return

        # формат: /volume 7d
        if len(context.args) == 1 and context.args[0].endswith("d"):

            start, end = parse_days_format(context.args[0])

            await send_volume(update, start, end)
            return

        # формат: /volume DATE_FROM
        if len(context.args) == 1:

            start = datetime.strptime(
                context.args[0], "%Y-%m-%d"
            ).date()

            end = today

            await send_volume(update, start, end)
            return

        # формат: /volume DATE_FROM DATE_TO
        if len(context.args) == 2:

            start = datetime.strptime(
                context.args[0], "%Y-%m-%d"
            ).date()

            end = datetime.strptime(
                context.args[1], "%Y-%m-%d"
            ).date()

            await send_volume(update, start, end)
            return

    except Exception as e:

        await update.message.reply_text(f"Error: {str(e)}")


# ===== /today =====
async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    today = date.today()

    await send_volume(update, today, today)


# ===== /week =====
async def week_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    today = date.today()
    start = today - timedelta(days=7)

    await send_volume(update, start, today)

# ===== /pweek =====
async def points_week_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        start_dt, end_dt = get_last_tuesday_15()

        await update.message.reply_text("Counting volume...")


        volume = calculate_volume_dt(start_dt, end_dt)

        await update.message.reply_text(
            f"Volume CREATE orders\n"
            f"{start_dt.astimezone(BERLIN_TZ).strftime('%Y-%m-%d %H:%M')} → {end_dt.astimezone(BERLIN_TZ).strftime('%Y-%m-%d')}\n\n"
            f"${volume:.2f}"
        )

    except Exception as e:
        await update.message.reply_text(f"Error: {str(e)}")



# ===== /month =====
async def month_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    today = date.today()
    start = today - timedelta(days=30)

    await send_volume(update, start, today)


# ===== /orders =====
async def orders_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.reply_text("Loading limit orders...")
        orders = fetch_open_limit_orders()
        await update.message.reply_text(format_orders_message(orders), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Ошибка: {str(e)}")


# ===== main =====
def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN (or TELEGRAM_TOKEN) is not set.")

    start_keepalive_server()
    delete_webhook_if_needed()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("volume", volume_command))
    app.add_handler(CommandHandler("today", today_command))
    app.add_handler(CommandHandler("week", week_command))
    app.add_handler(CommandHandler("month", month_command))
    app.add_handler(CommandHandler("pweek", points_week_command))
    app.add_handler(CommandHandler("orders", orders_command))

    print("Bot started")

    # Python 3.14+ may not provide a default loop in main thread.
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
