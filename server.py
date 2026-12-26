#!/usr/bin/env python3
"""Two-player UNO over room codes.

Zero external dependencies: Python 3.9+ standard library only.
Real-time updates are delivered via Server-Sent Events (SSE), actions via POST.

Run:  python server.py [port]
Then open http://<your-ip>:8000 on both devices and share the room code / invite link.
"""

import json
import os
import queue
import random
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000

COLORS = ["red", "yellow", "green", "blue"]
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
UNO_WINDOW = 5.0       # seconds to press UNO after reaching 1 card
CATCH_WINDOW = 15.0    # seconds opponent has to catch a missed UNO
IDLE_TIMEOUT = 7200.0  # drop empty rooms after 2 hours

LOCK = threading.RLock()
ROOMS = {}
_seq_counter = 0


def next_seq():
    global _seq_counter
    _seq_counter += 1
    return _seq_counter


def make_card(color, value, uid):
    return {"id": f"{color}_{value}_{uid}", "color": color, "value": value}


def build_deck():
    deck = []
    uid = 0
    for color in COLORS:
        deck.append(make_card(color, "0", uid)); uid += 1
        for value in [str(i) for i in range(1, 10)] + ["skip", "reverse", "draw2"]:
            deck.append(make_card(color, value, uid)); uid += 1
            deck.append(make_card(color, value, uid)); uid += 1
    for _ in range(4):
        deck.append(make_card("wild", "wild", uid)); uid += 1
    for _ in range(4):
        deck.append(make_card("wild", "wild4", uid)); uid += 1
    random.shuffle(deck)
    return deck


def card_points(card):
    val = card["value"]
    if val.isdigit():
        return int(val)
    return 50 if val.startswith("wild") else 20


def new_code():
    while True:
        code = "".join(random.choice(CODE_ALPHABET) for _ in range(6))
        if code not in ROOMS:
            return code


def new_token():
    return "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(24))


def log_event(room, text):
    room["log"].insert(0, {"text": text, "t": time.time()})
    del room["log"][10:]


def draw_one(room):
    if not room["deck"]:
        if len(room["discard"]) > 1:
            top = room["discard"].pop()
            room["deck"] = room["discard"]
            random.shuffle(room["deck"])
            room["discard"] = [top]
        else:
            room["deck"] = build_deck()
    return room["deck"].pop()


def draw_cards(room, pidx, count):
    hand = room["players"][pidx]["hand"]
    for _ in range(count):
        hand.append(draw_one(room))
    return count


def clear_uno_flags(player):
    player["pending_uno"] = False
    player["uno_deadline"] = None
    player["catchable"] = False
    player["catch_deadline"] = None
    player["uno_called"] = False


def advance(room, steps=1):
    # Two-player game: always two seats, so direction flips are simply skips.
    room["current"] = (room["current"] + steps) % 2
    room["drew_card"] = False


def expire_timers(room):
    """Returns True if any state changed (so clients should be notified)."""
    changed = False
    now = time.time()
    if room["status"] != "playing":
        return False
    for i, p in enumerate(room["players"]):
        if p["pending_uno"] and now >= p["uno_deadline"]:
            p["pending_uno"] = False
            p["uno_deadline"] = None
            p["catchable"] = True
            p["catch_deadline"] = now + CATCH_WINDOW
            log_event(room, f"{p['name']} forgot to call UNO!")
            changed = True
        elif p["catchable"] and now >= p["catch_deadline"]:
            p["catchable"] = False
            p["catch_deadline"] = None
            changed = True
    return changed


def start_round(room, starter=None):
    deck = build_deck()
    room["deck"] = deck
    room["discard"] = []
    for p in room["players"]:
        p["hand"] = [deck.pop() for _ in range(7)]
        clear_uno_flags(p)
    # First flipped card must not be a Wild.
    while True:
        card = deck.pop()
        if card["color"] != "wild":
            room["discard"].append(card)
            break
        deck.insert(0, card)
    room["current_color"] = room["discard"][-1]["color"]
    room["current"] = starter if starter is not None else random.randrange(2)
    room["direction"] = 1
    room["pending_draw"] = 0
    room["challenge"] = None
    room["drew_card"] = False
    room["status"] = "playing"
    room["winner"] = None
    room["last_event"] = {"kind": "start", "by": None, "seq": next_seq()}
    room["last_activity"] = time.time()
    log_event(room, f"Round {room['round']} started — {room['players'][room['current']]['name']} goes first.")
    room["round"] += 1


def finish_round(room, winner_idx):
    loser_idx = 1 - winner_idx
    points = sum(card_points(c) for c in room["players"][loser_idx]["hand"])
    room["scores"][winner_idx] += points
    room["status"] = "finished"
    room["winner"] = winner_idx
    room["challenge"] = None
    room["pending_draw"] = 0
    room["drew_card"] = False
    for p in room["players"]:
        clear_uno_flags(p)
    room["last_event"] = {"kind": "win", "by": winner_idx, "points": points, "seq": next_seq()}
    room["last_activity"] = time.time()
    log_event(room, f"{room['players'][winner_idx]['name']} wins! +{points} points.")


def can_play(room, pidx, card):
    top = room["discard"][-1]
    if room["pending_draw"] > 0:
        return card["color"] != "wild" and card["value"] == "draw2"
    if card["color"] == "wild":
        # Wild +4 is always playable; the opponent may challenge its legality.
        return True
    return card["color"] == room["current_color"] or card["value"] == top["value"]


def broadcast(room):
    subs = list(room["subs"])
    if not subs:
        return
    for sub in subs:
        state = view_for(room, sub["pid"])
        payload = json.dumps({"type": "state", "state": state}, separators=(",", ":"))
        try:
            sub["q"].put_nowait("data: " + payload + "\n\n")
        except queue.Full:
            pass


def view_for(room, pid):
    players = []
    for i, p in enumerate(room["players"]):
        is_self = p["id"] == pid
        now = time.time()
        uno_left = None
        if p["pending_uno"] and p["uno_deadline"]:
            uno_left = max(0.0, p["uno_deadline"] - now)
        players.append({
            "id": p["id"],
            "name": p["name"],
            "count": len(p["hand"]),
            "hand": [dict(c) for c in p["hand"]] if is_self else None,
            "uno_called": p["uno_called"],
            "pending_uno": bool(p["pending_uno"] and is_self),
            "uno_seconds": uno_left if is_self else None,
            "catchable": p["catchable"] and not is_self,
            "connected": any(s["pid"] == p["id"] for s in room["subs"]),
        })
    ch = room["challenge"]
    public_challenge = {"by": ch["by"], "target": ch["target"]} if ch else None
    top = room["discard"][-1] if room["discard"] else None
    return {
        "code": room["code"],
        "status": room["status"],
        "round": room["round"],
        "scores": list(room["scores"]),
        "current": room["current"],
        "current_color": room["current_color"],
        "pending_draw": room["pending_draw"],
        "drew_card": room["drew_card"],
        "challenge": public_challenge,
        "discard_top": top,
        "discard": [dict(c) for c in room["discard"][-5:]],
        "deck_count": len(room["deck"]),
        "players": players,
        "winner": room["winner"],
        "log": room["log"][:6],
        "chat": room["chat"][-40:],
        "last_event": room["last_event"],
        "server_time": time.time(),
    }


def fail(msg):
    return {"ok": False, "error": msg}


def handle_action(room, pidx, data):
    action = data.get("type")
    pid = room["players"][pidx]["id"]
    p = room["players"][pidx]
    opp_idx = 1 - pidx
    opp = room["players"][opp_idx]
    now = time.time()
    room["last_activity"] = now

    if action == "start":
        if pidx != 0:
            return fail("Only the room creator can start.")
        if room["status"] != "waiting":
            return fail("Game already started.")
        if not opp["joined"]:
            return fail("Waiting for the other player to join.")
        start_round(room)
        broadcast(room)
        return {"ok": True}

    if action == "rematch":
        if room["status"] != "finished":
            return fail("Round is still in progress.")
        start_round(room, starter=opp_idx)
        broadcast(room)
        return {"ok": True}

    if action == "chat":
        text = str(data.get("text", ""))[:160].strip()
        if not text:
            return fail("Empty message.")
        room["chat"].append({"by": pid, "name": p["name"], "text": text, "t": now})
        del room["chat"][:-40]
        room["last_event"] = {"kind": "chat", "by": pid, "seq": next_seq()}
        broadcast(room)
        return {"ok": True}

    if room["status"] != "playing":
        return fail("Game is not in progress.")

    if action == "uno":
        if not (p["pending_uno"] and now <= p["uno_deadline"] + 3):
            return fail("Nothing to call UNO for right now.")
        p["pending_uno"] = False
        p["uno_deadline"] = None
        p["uno_called"] = True
        p["catchable"] = False
        p["catch_deadline"] = None
        log_event(room, f"{p['name']} called UNO!")
        room["last_event"] = {"kind": "uno", "by": pid, "seq": next_seq()}
        broadcast(room)
        return {"ok": True}

    if action == "catch_uno":
        if not (opp["catchable"] and now <= opp["catch_deadline"]):
            return fail("No missed UNO to catch.")
        opp["catchable"] = False
        opp["catch_deadline"] = None
        draw_cards(room, opp_idx, 2)
        log_event(room, f"{p['name']} caught {opp['name']}'s missing UNO! +2 cards.")
        room["last_event"] = {"kind": "penalty", "by": pid, "seq": next_seq()}
        broadcast(room)
        return {"ok": True}

    if room["challenge"]:
        ch = room["challenge"]
        if action == "challenge":
            if ch["by"] != pidx:
                return fail("Only the challenged player can challenge.")
            room["challenge"] = None
            if ch["legal"]:
                draw_cards(room, pidx, 6)
                room["current"] = ch["target"]
                log_event(room, f"Challenge failed — {p['name']} draws 6!")
                room["last_event"] = {"kind": "challenge_fail", "by": pid, "seq": next_seq()}
            else:
                draw_cards(room, ch["target"], 4)
                room["current"] = pidx
                log_event(room, f"Challenge successful! {opp['name']} draws 4.")
                room["last_event"] = {"kind": "challenge_ok", "by": pid, "seq": next_seq()}
            room["drew_card"] = False
            broadcast(room)
            return {"ok": True}
        if action == "accept":
            if ch["by"] != pidx:
                return fail("Only the challenged player can respond.")
            room["challenge"] = None
            draw_cards(room, pidx, 4)
            room["current"] = ch["target"]
            room["drew_card"] = False
            log_event(room, f"{p['name']} takes the +4.")
            room["last_event"] = {"kind": "draw_penalty", "by": pid, "count": 4, "seq": next_seq()}
            broadcast(room)
            return {"ok": True}
        return fail("Resolve the Wild +4 first (Challenge or Accept).")

    if room["current"] != pidx:
        return fail("It's not your turn.")

    if action == "play":
        card_id = str(data.get("card_id", ""))
        card = next((c for c in p["hand"] if c["id"] == card_id), None)
        if card is None:
            return fail("You don't have that card.")
        if not can_play(room, pidx, card):
            return fail("That card can't be played right now.")
        color = data.get("color")
        if card["color"] == "wild" and color not in COLORS:
            return fail("Pick a color first.")

        was_legal_wild4 = not any(c["color"] == room["current_color"] for c in p["hand"])
        p["hand"].remove(card)
        room["discard"].append(card)
        room["current_color"] = color if card["color"] == "wild" else card["color"]
        clear_uno_flags(p)
        room["drew_card"] = False
        val = card["value"]

        if val == "wild4":
            room["challenge"] = {"by": opp_idx, "target": pidx, "legal": was_legal_wild4}
            log_event(room, f"{p['name']} played Wild +4 ({room['current_color']}).")
            room["last_event"] = {"kind": "wild4", "by": pid, "seq": next_seq()}
        elif val == "draw2":
            room["pending_draw"] += 2
            advance(room, 1)
            log_event(room, f"{p['name']} played +2 ({room['current_color']}).")
            room["last_event"] = {"kind": "draw2", "by": pid, "seq": next_seq()}
        elif val in ("skip", "reverse"):
            advance(room, 2)
            label = "Skip" if val == "skip" else "Reverse"
            log_event(room, f"{p['name']} played {label} — goes again!")
            room["last_event"] = {"kind": "skip", "by": pid, "seq": next_seq()}
        else:
            advance(room, 1)
            room["last_event"] = {"kind": "play", "by": pid, "seq": next_seq()}

        if len(p["hand"]) == 0:
            finish_round(room, pidx)
        elif len(p["hand"]) == 1:
            p["pending_uno"] = True
            p["uno_deadline"] = now + UNO_WINDOW
            p["uno_called"] = False
        broadcast(room)
        return {"ok": True}

    if action == "draw":
        if room["drew_card"]:
            return fail("Play the card you drew or pass.")
        if room["pending_draw"] > 0:
            n = room["pending_draw"]
            room["pending_draw"] = 0
            draw_cards(room, pidx, n)
            advance(room, 1)
            log_event(room, f"{p['name']} draws {n} and loses a turn.")
            room["last_event"] = {"kind": "draw_penalty", "by": pid, "count": n, "seq": next_seq()}
        else:
            card = draw_one(room)
            p["hand"].append(card)
            room["drew_card"] = True
            room["last_event"] = {"kind": "draw", "by": pid, "seq": next_seq()}
            if not can_play(room, pidx, card):
                advance(room, 1)
                log_event(room, f"{p['name']} draws a card.")
        broadcast(room)
        return {"ok": True}

    if action == "pass":
        if not room["drew_card"]:
            return fail("You can only pass right after drawing.")
        advance(room, 1)
        log_event(room, f"{p['name']} passes.")
        room["last_event"] = {"kind": "pass", "by": pid, "seq": next_seq()}
        broadcast(room)
        return {"ok": True}

    return fail("Unknown action.")


class Handler(BaseHTTPRequestHandler):
    server_version = "UnoRoom/1.0"

    def log_message(self, fmt, *args):
        # Keep the console clean; only surface unexpected 5xx errors.
        try:
            status = int(args[1]) if len(args) > 1 else 200
        except (TypeError, ValueError):
            return
        if status >= 500:
            sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def _send_bytes(self, data, code=200, content_type="application/json; charset=utf-8", extra_headers=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_json(self, obj, code=200):
        self._send_bytes(json.dumps(obj, separators=(",", ":")).encode("utf-8"), code)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:
            return {}
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _static(self, filename, content_type):
        path = os.path.join(PUBLIC_DIR, filename)
        if not os.path.isfile(path):
            self._send_json({"error": "Not found"}, 404)
            return
        with open(path, "rb") as f:
            self._send_bytes(f.read(), 200, content_type)

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route in ("/", "/index.html"):
            self._static("index.html", "text/html; charset=utf-8")
        elif route == "/styles.css":
            self._static("styles.css", "text/css; charset=utf-8")
        elif route == "/app.js":
            self._static("app.js", "application/javascript; charset=utf-8")
        elif route == "/favicon.svg":
            self._static("favicon.svg", "image/svg+xml")
        elif route == "/events":
            self._sse(qs)
        elif route == "/api/room":
            code = (qs.get("room", [""])[0] or "").upper()
            pid = qs.get("pid", [""])[0]
            token = qs.get("token", [""])[0]
            with LOCK:
                room = ROOMS.get(code)
                if not room:
                    self._send_json({"ok": False, "error": "Room not found."}, 404)
                    return
                pidx = next((i for i, p in enumerate(room["players"]) if p["id"] == pid and p["token"] == token), -1)
                if pidx < 0:
                    self._send_json({"ok": False, "error": "Invalid player."}, 403)
                    return
                expire_timers(room)
                self._send_json({"ok": True, "state": view_for(room, pid)})
        else:
            self._send_json({"error": "Not found"}, 404)

    def _sse(self, qs):
        code = (qs.get("room", [""])[0] or "").upper()
        pid = qs.get("pid", [""])[0]
        token = qs.get("token", [""])[0]
        with LOCK:
            room = ROOMS.get(code)
            pidx = -1
            if room:
                pidx = next((i for i, p in enumerate(room["players"]) if p["id"] == pid and p["token"] == token), -1)
            if pidx < 0:
                self._send_json({"ok": False, "error": "Invalid room or player."}, 403)
                return
            expire_timers(room)
            sub = {"q": queue.Queue(maxsize=40), "pid": pid}
            room["subs"].append(sub)
            initial = json.dumps({"type": "state", "state": view_for(room, pid)}, separators=(",", ":"))

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
            self.wfile.flush()
            last_ping = time.time()
            while True:
                try:
                    msg = sub["q"].get(timeout=10.0)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                    last_ping = time.time()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.time()
                if time.time() - last_ping > 30:
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with LOCK:
                r = ROOMS.get(code)
                if r:
                    r["subs"] = [s for s in r["subs"] if s is not sub]
                    broadcast(r)

    def do_POST(self):
        parsed = urlparse(self.path)
        route = parsed.path
        data = self._read_json()

        if route == "/api/create":
            name = re.sub(r"\s+", " ", str(data.get("name", ""))).strip()[:16] or "Player 1"
            with LOCK:
                code = new_code()
                pid = "p1_" + new_token()[:10]
                token = new_token()
                room = {
                    "code": code,
                    "players": [
                        {"id": pid, "token": token, "name": name, "hand": [], "joined": True,
                         "pending_uno": False, "uno_deadline": None, "catchable": False,
                         "catch_deadline": None, "uno_called": False},
                        {"id": None, "token": None, "name": None, "hand": [], "joined": False,
                         "pending_uno": False, "uno_deadline": None, "catchable": False,
                         "catch_deadline": None, "uno_called": False},
                    ],
                    "deck": [], "discard": [], "current_color": None, "current": 0,
                    "direction": 1, "pending_draw": 0, "challenge": None, "drew_card": False,
                    "status": "waiting", "winner": None, "scores": [0, 0], "round": 1,
                    "log": [], "chat": [], "subs": [], "last_event": None,
                    "last_activity": time.time(),
                }
                ROOMS[code] = room
                self._send_json({"ok": True, "code": code, "pid": pid, "token": token})
            return

        if route == "/api/join":
            code = re.sub(r"[^A-Za-z0-9]", "", str(data.get("room", ""))).upper()
            name = re.sub(r"\s+", " ", str(data.get("name", ""))).strip()[:16] or "Player 2"
            with LOCK:
                room = ROOMS.get(code)
                if not room:
                    self._send_json(fail("Room not found. Check the code."), 404)
                    return
                seat = room["players"][1]
                if not seat["joined"]:
                    pid = "p2_" + new_token()[:10]
                    token = new_token()
                    seat.update({"id": pid, "token": token, "name": name, "joined": True})
                    log_event(room, f"{name} joined the room.")
                elif seat["token"] == data.get("token") and seat["id"] == data.get("pid"):
                    pid, token = seat["id"], seat["token"]
                else:
                    self._send_json(fail("This room already has two players."), 409)
                    return
                broadcast(room)
                self._send_json({"ok": True, "code": code, "pid": pid, "token": token})
            return

        if route == "/api/action":
            code = str(data.get("room", "")).upper()
            pid = str(data.get("pid", ""))
            token = str(data.get("token", ""))
            with LOCK:
                room = ROOMS.get(code)
                if not room:
                    self._send_json(fail("Room not found."), 404)
                    return
                pidx = next((i for i, p in enumerate(room["players"])
                             if p["id"] == pid and p["token"] == token and p["joined"]), -1)
                if pidx < 0:
                    self._send_json(fail("You are not in this room."), 403)
                    return
                expire_timers(room)
                result = handle_action(room, pidx, data)
                self._send_json(result)
            return

        self._send_json({"error": "Not found"}, 404)


def watchdog():
    while True:
        time.sleep(0.5)
        with LOCK:
            for code in list(ROOMS):
                room = ROOMS[code]
                try:
                    if expire_timers(room):
                        broadcast(room)
                    if not room["subs"] and time.time() - room["last_activity"] > IDLE_TIMEOUT:
                        del ROOMS[code]
                except Exception as exc:
                    sys.stderr.write(f"[watchdog] {code}: {exc}\n")


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


def main():
    threading.Thread(target=watchdog, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print("\n  UNO room server is running!\n", flush=True)
    print(f"  On this computer:  http://localhost:{PORT}", flush=True)
    for ip in local_ips():
        print(f"  On other devices:  http://{ip}:{PORT}", flush=True)
    print("\n  Share the link or the 6-letter room code with player 2.", flush=True)
    print("  Press Ctrl+C to stop.\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
