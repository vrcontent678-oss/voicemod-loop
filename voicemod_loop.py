import asyncio
import json
import logging
import os
import random
import sys
import uuid

import websockets

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
VOICEMOD_WS_URL = os.getenv("VOICEMOD_WS_URL", "ws://127.0.0.1:59129/v1/?v=3.6")
VOICEMOD_API_KEY = os.getenv("VOICEMOD_API_KEY", "controlapi-nJevJCbbp")

# Exact durations (seconds). Multiple keys per song so apostrophes / extra
# text ("(Official Visualizer)", "asteria - ", etc.) still match.
SONG_DURATIONS_SECONDS = {
    # 1:36
    "woah": 96.0,
    # 2:37
    "skin to skin": 157.0,
    # 2:11
    "arteriez!": 131.0,
    "arteriez": 131.0,
    # 2:10
    "keep me going": 130.0,
    # 1:55
    "purple rain": 115.0,
    # 1:45
    "1tap": 105.0,
    # 1:41
    "i dont like you": 101.0,
    "i don't like you": 101.0,
    # 1:54
    "why cant i be happy": 114.0,
    "why can't i be happy": 114.0,
    "be happy": 114.0,
    # 3:00
    "i didnt need you anyway": 180.0,
    "i didn't need you anyway": 180.0,
    "need you anyway": 180.0,
}

DEFAULT_CLIP_DELAY_SECONDS = 15.0
PAUSE_BETWEEN_SOUNDS_SECONDS = 0.5

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(SCRIPT_DIR, "voicemod_loop.log")
CONFIG_PATH = os.path.join(SCRIPT_DIR, "voicemod_config.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_PATH, mode="w", encoding="utf-8"),
    ],
)
logger = logging.getLogger("voicemod-loop")


# ---------------------------------------------------------------------------
# Config persistence
# ---------------------------------------------------------------------------
def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        logger.warning("Could not save config: %s", e)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def new_id() -> str:
    return str(uuid.uuid4())


def sound_label(sound: dict, fallback: str = "Unknown") -> str:
    return sound.get("name") or sound.get("Name") or fallback


def sound_filename(sound: dict) -> str | None:
    return (
        sound.get("FileName")
        or sound.get("Filename")
        or sound.get("fileName")
        or sound.get("id")
    )


def _norm(s: str) -> str:
    """Lowercase and strip apostrophes/curly quotes so 'can't' == 'cant'."""
    return (
        s.lower()
        .replace("'", "")
        .replace("\u2019", "")  # right single quote
        .replace("\u2018", "")  # left single quote
    )


def get_sound_duration(sound: dict) -> float:
    name = sound_label(sound, "")
    fn = sound_filename(sound) or ""
    stem = os.path.splitext(os.path.basename(fn))[0] if fn else ""

    name_n = _norm(name)
    fn_n = _norm(fn)
    stem_n = _norm(stem)

    # 1) Exact match (apostrophe-insensitive)
    for key, seconds in SONG_DURATIONS_SECONDS.items():
        lk = _norm(key)
        if lk == name_n or lk == fn_n or lk == stem_n:
            logger.info("Duration (exact): %.1fs  [%s]", seconds, key)
            return float(seconds)

    # 2) Substring match (>= 4 chars so short keys don't over-match)
    for key, seconds in SONG_DURATIONS_SECONDS.items():
        lk = _norm(key)
        if len(lk) >= 4 and (lk in name_n or lk in fn_n):
            logger.info("Duration (substring): %.1fs  [%s]", seconds, key)
            return float(seconds)

    # 3) Metadata from Voicemod (rarely present)
    for field in ("duration", "length"):
        val = sound.get(field)
        if isinstance(val, (int, float)) and val > 0:
            logger.info("Duration (metadata %s): %.1fs", field, val)
            return float(val)

    logger.warning("No duration for '%s' — using default %.1fs.",
                   name or "Unknown", DEFAULT_CLIP_DELAY_SECONDS)
    return DEFAULT_CLIP_DELAY_SECONDS


def extract_soundboards(resp: dict) -> list[dict]:
    candidates = []
    ao = resp.get("actionObject")
    if isinstance(ao, dict):
        candidates += [ao.get("soundboards"), ao.get("soundboard"),
                       ao.get("items"), ao.get("list")]
    pl = resp.get("payload")
    if isinstance(pl, dict):
        candidates += [pl.get("soundboards"), pl.get("soundboard")]
        if isinstance(pl.get("actionObject"), dict):
            candidates.append(pl["actionObject"].get("soundboards"))
    candidates.append(resp.get("soundboards"))

    for c in candidates:
        if isinstance(c, list):
            boards = []
            for b in c:
                if isinstance(b, dict):
                    if "sounds" not in b and isinstance(b.get("memes"), list):
                        b = dict(b)
                        b["sounds"] = b["memes"]
                    boards.append(b)
            if boards:
                return boards
    return []


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------
class VoicemodClient:
    def __init__(self, ws):
        self.ws = ws
        self.pending: dict[str, asyncio.Future] = {}
        self.reader_task: asyncio.Task | None = None

    async def start(self) -> None:
        self.reader_task = asyncio.create_task(self._reader())

    async def _reader(self) -> None:
        try:
            async for raw in self.ws:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("Non-JSON: %r", raw)
                    continue
                req_id = data.get("id") or data.get("actionID")
                if req_id and req_id in self.pending:
                    fut = self.pending.pop(req_id)
                    if not fut.done():
                        fut.set_result(data)
                else:
                    logger.debug("Event: %s", data)
        except websockets.ConnectionClosed:
            logger.info("WebSocket closed.")
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("closed"))
            self.pending.clear()
        except Exception as e:
            logger.warning("Reader stopped: %s", e)

    async def send_and_wait(self, action: str, payload: dict | None = None,
                            timeout: float = 5.0) -> dict | None:
        req_id = new_id()
        msg = {"action": action, "id": req_id, "payload": payload or {}}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[req_id] = fut
        try:
            await self.ws.send(json.dumps(msg))
        except Exception as e:
            self.pending.pop(req_id, None)
            logger.warning("Send %s failed: %s", action, e)
            return None
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self.pending.pop(req_id, None)
            logger.warning("Timeout for %s", action)
            return None
        except Exception as e:
            self.pending.pop(req_id, None)
            logger.warning("Wait for %s failed: %s", action, e)
            return None

    async def send_nowait(self, action: str, payload: dict | None = None) -> bool:
        msg = {"action": action, "id": new_id(), "payload": payload or {}}
        try:
            await self.ws.send(json.dumps(msg))
            logger.info(">> %s %s", action, payload or {})
            return True
        except Exception as e:
            logger.warning("Send %s failed: %s", action, e)
            return False

    async def close(self) -> None:
        if self.reader_task:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except (asyncio.CancelledError, Exception):
                pass


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------
async def register_client(client: VoicemodClient) -> bool:
    logger.info("STEP: registerClient")
    resp = await client.send_and_wait(
        "registerClient", {"clientKey": VOICEMOD_API_KEY}, timeout=5.0
    )
    if not resp:
        logger.error("registerClient: no reply.")
        return False
    status = (resp.get("payload") or {}).get("status") or {}
    if status.get("code") == 200:
        logger.info("Registered OK.")
        return True
    logger.error("registerClient rejected: %s", status)
    return False


async def fetch_soundboards(client: VoicemodClient) -> list[dict]:
    for action in ("getAllSoundboard", "getMemes", "getSoundboards", "getSoundboard"):
        logger.info("STEP: %s", action)
        resp = await client.send_and_wait(action, {}, timeout=8.0)
        if not resp:
            continue
        boards = extract_soundboards(resp)
        if boards:
            logger.info("%s returned %d board(s).", action, len(boards))
            return boards
    return []


def prompt_for_soundboard(boards: list[dict]) -> dict | None:
    print("\nAvailable Soundboards:")
    for i, b in enumerate(boards, 1):
        name = b.get("name") or f"Board {i}"
        enabled = "enabled" if b.get("enabled", True) else "DISABLED"
        print(f"  {i}. {name} ({len(b.get('sounds', []))} sounds) [{enabled}]")
    try:
        while True:
            c = input(f"\nChoose [1-{len(boards)}] (Ctrl+C to abort): ").strip()
            if c.isdigit() and 1 <= int(c) <= len(boards):
                return boards[int(c) - 1]
            print("Invalid choice.")
    except (EOFError, KeyboardInterrupt):
        return None


def pick_board(boards: list[dict]) -> dict | None:
    config = load_config()
    force_pick = "--pick" in sys.argv
    saved_name = config.get("soundboard_name")

    if not force_pick and saved_name:
        for b in boards:
            if b.get("name") == saved_name:
                n = len(b.get("sounds", []))
                logger.info("Using saved soundboard: '%s' (%d sounds).", saved_name, n)
                print(f"\nUsing saved soundboard: {saved_name} ({n} sounds)")
                print("(Run with --pick or delete voicemod_config.json to change.)\n")
                return b
        logger.warning("Saved soundboard '%s' not found — please pick one.", saved_name)

    board = prompt_for_soundboard(boards)
    if board is None:
        return None
    name = board.get("name", "")
    if name:
        config["soundboard_name"] = name
        save_config(config)
        logger.info("Saved soundboard choice: '%s'", name)
    return board


async def play_and_wait(client: VoicemodClient, sound: dict, board_name: str) -> bool:
    fn = sound_filename(sound)
    label = sound_label(sound, "Unknown")
    if not fn:
        logger.warning("Skip '%s' — no filename.", label)
        return False
    if sound.get("enabled") is False:
        logger.warning("Skip '%s' — disabled.", label)
        return False

    ok = await client.send_nowait("playMeme", {"FileName": fn, "IsKeyDown": True})
    if not ok:
        return False

    duration = get_sound_duration(sound)
    wait = duration + PAUSE_BETWEEN_SOUNDS_SECONDS
    logger.info("[%s] '%s' — waiting %.1fs (duration %.1fs + %.1fs pause).",
                board_name, label, wait, duration, PAUSE_BETWEEN_SOUNDS_SECONDS)
    await asyncio.sleep(wait)
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def run_loop() -> None:
    logger.info("Connecting to %s ...", VOICEMOD_WS_URL)
    try:
        ws = await websockets.connect(VOICEMOD_WS_URL, max_size=2**23)
    except Exception as e:
        logger.error("Connect failed: %s", e)
        return

    client = VoicemodClient(ws)
    await client.start()
    try:
        if not await register_client(client):
            return

        boards = await fetch_soundboards(client)
        if not boards:
            logger.error("No soundboards returned.")
            return

        board = pick_board(boards)
        if board is None:
            logger.info("User aborted.")
            return

        board_name = board.get("name", "Board")
        sounds = [s for s in board.get("sounds", []) if isinstance(s, dict)]
        if not sounds:
            logger.error("Board has no sounds.")
            return

        logger.info("Locked '%s' (%d sounds). Looping — Ctrl+C to stop.",
                    board_name, len(sounds))

        last_fn = None
        while True:
            pool = [s for s in sounds if sound_filename(s) != last_fn] if len(sounds) > 1 else sounds
            if not pool:
                pool = sounds
            chosen = random.choice(pool)
            last_fn = sound_filename(chosen)

            try:
                if not await play_and_wait(client, chosen, board_name):
                    await asyncio.sleep(1.0)
            except websockets.ConnectionClosed:
                raise
            except Exception as e:
                logger.warning("Playback error on '%s': %s — trying next.",
                               sound_label(chosen), e)
                await asyncio.sleep(1.0)
    finally:
        try:
            await client.send_nowait("stopAllMemeSounds")
        except Exception:
            pass
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_loop())
    except KeyboardInterrupt:
        logger.info("Stopped by user.")
    except BaseException as e:
        logger.exception("Fatal error: %s", e)
    finally:
        logger.info("Process exiting.")