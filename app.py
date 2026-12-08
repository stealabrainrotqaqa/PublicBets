import os
import random
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

DB_PATH = os.environ.get("PUBLICBETS_DB", "publicbets.db")
API_KEY = os.environ.get("PUBLICBETS_API_KEY", "e27f749961fb345d605b1950aed68c6b")
BOT_ACCOUNTS = [
    b.strip()
    for b in os.environ.get("PUBLICBETS_BOTS", "PublicBot1").split(",")
    if b.strip()
]
WELCOME_BONUS = 1_000_000.0

BOT_STATE = {
    "last_heartbeat": 0.0,
    "bot_online": False,
    "online_players": set(),
}

CHICKEN_MULTS = [1.08, 1.24, 1.41, 1.62, 1.85, 2.11, 2.41, 3.10, 5.00]
CHICKEN_SESSIONS = {}  # username_key -> {"bet": float, "step": int, "mult": float, "active": bool}

RED_NUMBERS = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
AMOUNT_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*([kmb])?\s*$", re.IGNORECASE)


def parse_amount(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if raw is None:
        return 0.0
    text = str(raw).strip().replace(" ", "")
    if not text:
        return 0.0
    m = AMOUNT_RE.match(text)
    if not m:
        return 0.0
    num = float(m[1].replace(",", "."))
    suffix = (m[2] or "").lower()
    mult = {"k": 1_000.0, "m": 1_000_000.0, "b": 1_000_000_000.0}.get(suffix, 1.0)
    return num * mult


def generate_hex_32() -> str:
    return secrets.token_hex(16)


def is_bot_online() -> bool:
    return BOT_STATE["bot_online"] and (time.time() - BOT_STATE["last_heartbeat"] <= 8.0)


def is_player_online(username: str) -> bool:
    return username.strip().lower() in BOT_STATE["online_players"]


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username_key TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                uuid TEXT,
                verified INTEGER NOT NULL DEFAULT 0,
                verify_code INTEGER,
                verify_bot TEXT,
                hex_token TEXT NOT NULL,
                balance REAL NOT NULL DEFAULT 0,
                welcome_claimed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_deposits (
                id TEXT PRIMARY KEY,
                username_key TEXT NOT NULL,
                bot_name TEXT NOT NULL,
                amount REAL NOT NULL,
                purpose TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transfers (
                tx_id TEXT PRIMARY KEY,
                username_key TEXT NOT NULL,
                bot_name TEXT,
                amount REAL NOT NULL,
                direction TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


def require_bot_key(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        provided = request.headers.get("X-API-Key", "")
        if not API_KEY or provided != API_KEY:
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def pick_bot():
    return BOT_ACCOUNTS[0] if BOT_ACCOUNTS else "PublicBot1"


def format_short(val: float) -> str:
    n = float(val)
    if abs(n) >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B".rstrip("0").rstrip(".")
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.2f}M".rstrip("0").rstrip(".")
    if abs(n) >= 1_000:
        return f"{n / 1_000:.2f}K".rstrip("0").rstrip(".")
    return f"{int(n)}" if n.is_integer() else f"{n:.2f}"


def get_verified_user_balance(conn, key: str):
    user = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
    if not user or not user["verified"]:
        return None, "Oyun oynamak icin once hesabi dogrula."
    return float(user["balance"]), None


@app.route("/")
def home():
    return render_template("index.html")


@app.get("/api/bot/status")
def bot_status():
    return jsonify({"bot_online": is_bot_online(), "bot_name": pick_bot()})


@app.post("/api/bot/heartbeat")
@require_bot_key
def bot_heartbeat():
    data = request.get_json(silent=True) or {}
    players = data.get("online_players") or []
    BOT_STATE["last_heartbeat"] = time.time()
    BOT_STATE["bot_online"] = bool(data.get("bot_online", False))
    BOT_STATE["online_players"] = {str(p).strip().lower() for p in players if str(p).strip()}
    return jsonify({"ok": True, "bot_online": is_bot_online()})


@app.post("/api/auth/start-verify")
def start_verify():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    if len(username) < 2 or len(username) > 20:
        return jsonify({"error": "Gecerli bir Minecraft kullanici adi gir."}), 400

    key = username.lower()
    code = random.randint(100, 999)
    bot_name = pick_bot()
    hex_code = generate_hex_32()

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO users (username_key, username, verified, verify_code, verify_bot, hex_token, balance, welcome_claimed, created_at)
                VALUES (?, ?, 0, ?, ?, ?, 0, 0, ?)
                """,
                (key, username, code, bot_name, hex_code, now_iso()),
            )
            verified = False
            balance = 0.0
        else:
            verified = bool(row["verified"])
            balance = float(row["balance"])
            if not verified:
                conn.execute(
                    "UPDATE users SET username = ?, verify_code = ?, verify_bot = ? WHERE username_key = ?",
                    (username, code, bot_name, key),
                )
            else:
                code = row["verify_code"]
                bot_name = pick_bot()

        conn.execute(
            """
            INSERT INTO pending_deposits (id, username_key, bot_name, amount, purpose, status, created_at)
            VALUES (?, ?, ?, ?, 'verify', 'pending', ?)
            """,
            (str(uuid.uuid4()), key, bot_name, float(code), now_iso()),
        )
        conn.execute("COMMIT")

    return jsonify(
        {
            "username": username,
            "verified": verified,
            "bot_name": bot_name,
            "verify_amount": code,
            "command": f"/pay {bot_name} {code}",
            "balance": balance,
            "balance_formatted": format_short(balance),
        }
    )


@app.get("/api/auth/status")
def auth_status():
    username = (request.args.get("username") or "").strip()
    if not username:
        return jsonify({"error": "username gerekli"}), 400
    key = username.lower()

    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
        if not row:
            return jsonify({"exists": False, "verified": False})

        bal = float(row["balance"])
        return jsonify(
            {
                "exists": True,
                "username": row["username"],
                "verified": bool(row["verified"]),
                "balance": bal,
                "balance_formatted": format_short(bal),
            }
        )


@app.post("/api/deposit/request")
def deposit_request():
    if not is_bot_online():
        return jsonify({"error": "Bot su an offline, deposit yapilamaz."}), 400

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    amount = parse_amount(data.get("amount"))

    if not username:
        return jsonify({"error": "Once kullanici adini dogrula."}), 400

    if not is_player_online(username):
        return jsonify({"error": "Oyunda degilsin! Deposit icin Minecraft sunucusuna gir."}), 400

    if amount <= 0:
        return jsonify({"error": "Gecerli bir tutar gir (ornek: 1m, 500k, 1000)."}), 400

    key = username.lower()
    bot_name = pick_bot()
    req_id = str(uuid.uuid4())
    amt_str = str(int(amount)) if float(amount).is_integer() else str(amount)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
        if not user or not user["verified"]:
            conn.execute("ROLLBACK")
            return jsonify({"error": "Deposit icin once bot dogrulamasini tamamla."}), 400

        conn.execute(
            """
            INSERT INTO pending_deposits (id, username_key, bot_name, amount, purpose, status, created_at)
            VALUES (?, ?, ?, ?, 'deposit', 'pending', ?)
            """,
            (req_id, key, bot_name, float(amount), now_iso()),
        )
        conn.execute("COMMIT")

    return jsonify(
        {
            "request_id": req_id,
            "bot_name": bot_name,
            "amount": float(amount),
            "amount_formatted": format_short(amount),
            "command": f"/pay {bot_name} {amt_str}",
        }
    )


@app.post("/api/withdraw/request")
def withdraw_request():
    if not is_bot_online():
        return jsonify({"error": "Bot su an offline, withdraw yapilamaz."}), 400

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    amount = parse_amount(data.get("amount"))

    if not username or amount <= 0:
        return jsonify({"error": "Kullanici adi ve gecerli tutar gerekli."}), 400

    if not is_player_online(username):
        return jsonify({"error": "Oyunda degilsin! Withdraw icin Minecraft sunucusuna gir."}), 400

    key = username.lower()
    tx_id = str(uuid.uuid4())
    bot_name = pick_bot()

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
        if not user or not user["verified"]:
            conn.execute("ROLLBACK")
            return jsonify({"error": "Hesap dogrulanmamis."}), 400

        current_bal = float(user["balance"])
        if current_bal < amount:
            conn.execute("ROLLBACK")
            return jsonify({"error": "Yetersiz bakiye."}), 400

        new_bal = current_bal - amount
        conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
        conn.execute(
            """
            INSERT INTO transfers (tx_id, username_key, bot_name, amount, direction, status, created_at)
            VALUES (?, ?, ?, ?, 'withdraw', 'pending', ?)
            """,
            (tx_id, key, bot_name, float(amount), now_iso()),
        )
        conn.execute("COMMIT")

    return jsonify(
        {
            "tx_id": tx_id,
            "status": "pending",
            "amount": float(amount),
            "balance": new_bal,
            "balance_formatted": format_short(new_bal),
        }
    )


@app.post("/api/bot/deposit")
@require_bot_key
def bot_deposit():
    data = request.get_json(silent=True) or {}
    tx_id = (data.get("tx_id") or "").strip()
    player_name = (data.get("player_name") or "").strip()
    player_uuid = (data.get("player_uuid") or "").strip()
    bot_name = (data.get("bot_name") or pick_bot()).strip()
    amount = parse_amount(data.get("amount"))

    if not tx_id or not player_name or amount <= 0:
        return jsonify({"error": "eksik alan"}), 400

    key = player_name.lower()

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing_tx = conn.execute("SELECT tx_id FROM transfers WHERE tx_id = ?", (tx_id,)).fetchone()
        if existing_tx:
            conn.execute("ROLLBACK")
            return jsonify({"ok": True, "duplicate": True})

        user = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
        if not user:
            conn.execute(
                """
                INSERT INTO users (username_key, username, uuid, verified, hex_token, balance, welcome_claimed, created_at)
                VALUES (?, ?, ?, 0, ?, 0, 0, ?)
                """,
                (key, player_name, player_uuid, generate_hex_32(), now_iso()),
            )
            user = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()

        matched_pending = conn.execute(
            """
            SELECT * FROM pending_deposits
            WHERE username_key = ?
              AND LOWER(bot_name) = LOWER(?)
              AND status = 'pending'
              AND ABS(amount - ?) < 0.01
            ORDER BY created_at ASC LIMIT 1
            """,
            (key, bot_name, float(amount)),
        ).fetchone()

        added_balance = 0.0
        verified_now = False

        if matched_pending:
            conn.execute("UPDATE pending_deposits SET status = 'completed' WHERE id = ?", (matched_pending["id"],))
            if matched_pending["purpose"] == "verify":
                verified_now = True
                bonus = WELCOME_BONUS if not user["welcome_claimed"] else 0.0
                added_balance += bonus
                conn.execute(
                    """
                    UPDATE users
                    SET verified = 1, uuid = COALESCE(?, uuid), balance = balance + ?, welcome_claimed = 1
                    WHERE username_key = ?
                    """,
                    (player_uuid or None, bonus, key),
                )
            else:
                added_balance += amount
                conn.execute(
                    "UPDATE users SET balance = balance + ?, uuid = COALESCE(?, uuid) WHERE username_key = ?",
                    (float(amount), player_uuid or None, key),
                )
        else:
            added_balance += amount
            conn.execute(
                "UPDATE users SET balance = balance + ?, uuid = COALESCE(?, uuid) WHERE username_key = ?",
                (float(amount), player_uuid or None, key),
            )

        conn.execute(
            """
            INSERT INTO transfers (tx_id, username_key, bot_name, amount, direction, status, created_at)
            VALUES (?, ?, ?, ?, 'deposit', 'completed', ?)
            """,
            (tx_id, key, bot_name, float(amount), now_iso()),
        )
        conn.execute("COMMIT")

    return jsonify(
        {
            "ok": True,
            "verified_now": verified_now,
            "credited": float(added_balance),
        }
    )


@app.get("/api/bot/withdraw/pending")
@require_bot_key
def bot_withdraw_pending():
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT t.tx_id, u.username AS player_name, t.amount
            FROM transfers t
            JOIN users u ON u.username_key = t.username_key
            WHERE t.direction = 'withdraw' AND t.status = 'pending'
            ORDER BY t.created_at ASC LIMIT 1
            """
        ).fetchone()

    if not row:
        return jsonify(None)

    return jsonify(
        {
            "tx_id": row["tx_id"],
            "player_name": row["player_name"],
            "amount": float(row["amount"]),
        }
    )


@app.post("/api/bot/withdraw/confirm")
@require_bot_key
def bot_withdraw_confirm():
    data = request.get_json(silent=True) or {}
    tx_id = (data.get("tx_id") or "").strip()
    status = (data.get("status") or "completed").strip()

    if not tx_id:
        return jsonify({"error": "tx_id gerekli"}), 400

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        tx = conn.execute("SELECT * FROM transfers WHERE tx_id = ?", (tx_id,)).fetchone()
        if not tx:
            conn.execute("ROLLBACK")
            return jsonify({"error": "islem bulunamadi"}), 404

        if tx["status"] != "pending":
            conn.execute("ROLLBACK")
            return jsonify({"ok": True, "already_processed": True})

        if status == "completed":
            conn.execute("UPDATE transfers SET status = 'completed' WHERE tx_id = ?", (tx_id,))
        else:
            conn.execute("UPDATE transfers SET status = 'failed' WHERE tx_id = ?", (tx_id,))
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE username_key = ?",
                (float(tx["amount"]), tx["username_key"]),
            )
        conn.execute("COMMIT")

    return jsonify({"ok": True})


@app.post("/api/game/chicken/start")
def chicken_start():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    bet = parse_amount(data.get("bet"))
    if not username or bet <= 0:
        return jsonify({"error": "Kullanici adi ve gecerli bahis gerekli."}), 400

    key = username.lower()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bal, err = get_verified_user_balance(conn, key)
        if err:
            conn.execute("ROLLBACK")
            return jsonify({"error": err}), 400
        if bal < bet:
            conn.execute("ROLLBACK")
            return jsonify({"error": "Yetersiz bakiye."}), 400

        new_bal = round(bal - bet, 2)
        conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
        conn.execute("COMMIT")

    CHICKEN_SESSIONS[key] = {
        "bet": float(bet),
        "step": 0,
        "mult": 1.0,
        "active": True,
    }
    return jsonify(
        {
            "active": True,
            "step": 0,
            "multiplier": 1.0,
            "next_multiplier": CHICKEN_MULTS[0],
            "potential_payout": round(bet * CHICKEN_MULTS[0], 2),
            "balance": new_bal,
            "balance_formatted": format_short(new_bal),
            "steps": CHICKEN_MULTS,
        }
    )


@app.post("/api/game/chicken/step")
def chicken_step():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    if not username:
        return jsonify({"error": "Kullanici adi gerekli."}), 400

    key = username.lower()
    sess = CHICKEN_SESSIONS.get(key)
    if not sess or not sess.get("active"):
        return jsonify({"error": "Aktif Chicken turu yok, once Bet bas."}), 400

    next_step = sess["step"] + 1
    bust_chance = min(0.55, 0.16 + next_step * 0.05)
    busted = random.random() < bust_chance

    with get_db() as conn:
        bal, err = get_verified_user_balance(conn, key)
        if err:
            return jsonify({"error": err}), 400

    if busted:
        sess["active"] = False
        return jsonify(
            {
                "busted": True,
                "active": False,
                "step": next_step,
                "multiplier": 0.0,
                "payout": 0.0,
                "balance": bal,
                "balance_formatted": format_short(bal),
            }
        )

    idx = min(next_step - 1, len(CHICKEN_MULTS) - 1)
    mult = CHICKEN_MULTS[idx]
    sess["step"] = next_step
    sess["mult"] = mult
    potential = round(sess["bet"] * mult, 2)

    reached_end = next_step >= len(CHICKEN_MULTS)
    if reached_end:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur_bal, _ = get_verified_user_balance(conn, key)
            new_bal = round((cur_bal or 0.0) + potential, 2)
            conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
            conn.execute("COMMIT")
        sess["active"] = False
        return jsonify(
            {
                "busted": False,
                "cashed_out": True,
                "active": False,
                "step": next_step,
                "multiplier": mult,
                "payout": potential,
                "balance": new_bal,
                "balance_formatted": format_short(new_bal),
            }
        )

    next_mult = CHICKEN_MULTS[min(next_step, len(CHICKEN_MULTS) - 1)]
    return jsonify(
        {
            "busted": False,
            "cashed_out": False,
            "active": True,
            "step": next_step,
            "multiplier": mult,
            "next_multiplier": next_mult,
            "potential_payout": potential,
            "balance": bal,
            "balance_formatted": format_short(bal),
        }
    )


@app.post("/api/game/chicken/cashout")
def chicken_cashout():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    if not username:
        return jsonify({"error": "Kullanici adi gerekli."}), 400

    key = username.lower()
    sess = CHICKEN_SESSIONS.get(key)
    if not sess or not sess.get("active") or sess["step"] <= 0:
        return jsonify({"error": "Cekilecek aktif bir Chicken carpanin yok."}), 400

    payout = round(sess["bet"] * sess["mult"], 2)
    sess["active"] = False

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur_bal, err = get_verified_user_balance(conn, key)
        if err:
            conn.execute("ROLLBACK")
            return jsonify({"error": err}), 400
        new_bal = round((cur_bal or 0.0) + payout, 2)
        conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
        conn.execute("COMMIT")

    return jsonify(
        {
            "cashed_out": True,
            "active": False,
            "step": sess["step"],
            "multiplier": sess["mult"],
            "payout": payout,
            "balance": new_bal,
            "balance_formatted": format_short(new_bal),
        }
    )


@app.post("/api/game/play")
def play_game():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    game = (data.get("game") or "live_roulette").lower()
    bet = parse_amount(data.get("bet"))
    pick = str(data.get("pick") or "red").strip().lower()

    if not username or bet <= 0:
        return jsonify({"error": "Kullanici adi ve gecerli bahis gerekli."}), 400

    key = username.lower()

    if game == "live_roulette":
        rolled = random.randint(0, 36)
        color = "green" if rolled == 0 else ("red" if rolled in RED_NUMBERS else "black")
        won = False
        mult = 0.0

        if pick == "red" and color == "red":
            won, mult = True, 2.0
        elif pick == "black" and color == "black":
            won, mult = True, 2.0
        elif pick == "green" and color == "green":
            won, mult = True, 14.0
        elif pick == "1st12" and 1 <= rolled <= 12:
            won, mult = True, 3.0
        elif pick == "2nd12" and 13 <= rolled <= 24:
            won, mult = True, 3.0
        elif pick == "3rd12" and 25 <= rolled <= 36:
            won, mult = True, 3.0
        elif pick.isdigit() and int(pick) == rolled:
            won, mult = True, 36.0

        payout = round(bet * mult, 2) if won else 0.0

        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            bal, err = get_verified_user_balance(conn, key)
            if err:
                conn.execute("ROLLBACK")
                return jsonify({"error": err}), 400
            if bal < bet:
                conn.execute("ROLLBACK")
                return jsonify({"error": "Yetersiz bakiye."}), 400
            new_bal = round(bal - bet + payout, 2)
            conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
            conn.execute("COMMIT")

        return jsonify(
            {
                "game": game,
                "rolled": rolled,
                "color": color,
                "pick": pick,
                "bet": float(bet),
                "multiplier": mult,
                "payout": payout,
                "won": won,
                "balance": new_bal,
                "balance_formatted": format_short(new_bal),
            }
        )

    multipliers = [0.0, 0.5, 1.2, 1.5, 2.0, 3.5, 5.0]
    weights = [34, 16, 18, 13, 10, 6, 3]
    mult = random.choices(multipliers, weights=weights, k=1)[0]
    payout = round(bet * mult, 2)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bal, err = get_verified_user_balance(conn, key)
        if err:
            conn.execute("ROLLBACK")
            return jsonify({"error": err}), 400
        if bal < bet:
            conn.execute("ROLLBACK")
            return jsonify({"error": "Yetersiz bakiye."}), 400
        new_bal = round(bal - bet + payout, 2)
        conn.execute("UPDATE users SET balance = ? WHERE username_key = ?", (new_bal, key))
        conn.execute("COMMIT")

    return jsonify(
        {
            "game": game,
            "bet": float(bet),
            "multiplier": mult,
            "payout": payout,
            "won": payout > 0,
            "balance": new_bal,
            "balance_formatted": format_short(new_bal),
        }
    )


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)