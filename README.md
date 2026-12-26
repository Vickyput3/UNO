# UNO ♡ — two-player room-code game

A lightweight, self-hosted UNO website for two people on different devices. One player creates a room and shares the 6-letter code (or an invite link); the other joins and you play in real time.

No accounts, no database, no external packages — just Python's standard library and a modern browser.

## Run it

**Windows:** double-click `start.bat` (or run `python server.py` in this folder).

**Any OS:**
```bash
python server.py            # port 8000
python server.py 9000       # custom port
```

The server prints the address to open on each device, e.g.:
```
On this computer:  http://localhost:8000
On other devices:  http://192.168.1.42:8000
```

1. Player 1 opens the link, enters a name, and clicks **Create a room**.
2. Player 1 shares the **6-letter code** or **Copy invite link** with player 2.
3. Player 2 opens the link (or the same URL and types the code), joins, and the host clicks **Start game ♡**.

Both devices must be able to reach the computer running `server.py` (same Wi-Fi/LAN, or expose port 8000 publicly with a tunnel such as Cloudflare Tunnel / ngrok / Tailscale, or deploy to a host that supports Python). Rooms live in memory and are cleared when the server stops.

## Rules implemented

- Standard 108-card deck (0–9, Skip, Reverse, Draw Two per color, 4 Wild, 4 Wild Draw Four).
- **2-player rules:** Skip and Reverse make you go again; Draw Two makes the opponent draw 2 and lose their turn (you go again).
- **+2 stacking:** stack Draw Two cards of the active color, or take the accumulated pile and lose your turn.
- **Wild +4 challenge:** the opponent can **Accept** (draw 4) or **Challenge**. If the player had a card of the current color, they draw 4 instead and the challenger plays next; otherwise the challenger draws 6.
- **UNO call:** press the **UNO!** button within 5 seconds of reaching 1 card. If you forget, your opponent gets a **Catch UNO! +2** button for 15 seconds.
- Match scoring: number cards = face value, action cards = 20, Wild / Wild +4 = 50. First to empty their hand wins the round; **Play again** keeps the running score.
- Draw one card if you can't play; if it's playable you can play it or pass.
- Live chat + quick emotes, reconnect on refresh, sound effects toggle.

## Files

- `server.py` — HTTP/SSE server and authoritative game rules
- `public/index.html`, `public/styles.css`, `public/app.js` — client UI
- `start.bat` — Windows launcher
