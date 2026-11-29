import os, re, json, time, random, asyncio, threading, urllib.request, urllib.error, copy
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError
import common

WAT = timezone(timedelta(hours=1))
SERVER = str(os.environ.get("SERVER", "1"))
DEFAULT_CAP = int(os.environ.get("CAP", "51"))
STAGGER_MAX = int(os.environ.get("STAGGER_MAX", "60"))
RELOAD = int(os.environ.get("RELOAD_SECS", "120"))
IDLE = int(os.environ.get("IDLE_SECS", "30"))
def parse_keys(value):
    """Parse comma- or whitespace-separated API keys, preserving their order."""
    return list(dict.fromkeys(k.strip() for k in re.split(r"[,\s]+", value or "") if k.strip()))


POOL = parse_keys(os.environ.get("GEM_KEYS", ""))
SPARES = parse_keys(os.environ.get("GEM_KEY", ""))
# Keep the combined lists unique even when a key appears in both variables.
SPARES = [k for k in SPARES if k not in POOL]
ALL_KEYS = POOL + SPARES
GEM_BASE = os.environ.get("GEM_BASE", "https://generativelanguage.googleapis.com")
GEM_MODEL = os.environ.get("GEM_MODEL", "gemini-flash-lite-latest")
NOTICE_PARTS = ["pausing until around 12:00am tomorrow", "?s=limit"]
CUE = re.compile(r"let me|hold on|one sec|checking|searching|look(ing)? (it )?up|give me a (sec|min)|hang on|pulling", re.I)
BANNED = ["great explanation", "thanks for that", "could you elaborate", "fascinating", "great question", "that makes sense", "i see"]
NEEDED = ("GEM_KEY", "GIST_ID", "GIST_TOKEN", "ENC_KEY")

ACCOUNTS = {}
STATUS = {}
STATE_LOCK = threading.Lock()
PENDING_STATES = {}
PRIORITY_STATES = set()
STATE_WAKE = threading.Event()
STATE_WORKER_STARTED = False
STATE_FLUSH_INTERVAL = 5
# GitHub allows about 100 Gist updates per hour, so keep routine writes at one a minute by default.
STATE_MIN_PATCH_INTERVAL = max(15, int(os.environ.get("STATE_MIN_PATCH_SECS", "60")))
STATE_RELOAD_INTERVAL = max(30, int(os.environ.get("STATE_RELOAD_SECS", "120")))
STATE_LAST_PATCH = 0.0
STATE_LAST_RELOAD = {}
KEYS_GUARD = threading.Lock()
KEY_LOCKS = {}
KEY_LAST = {}
KEY_COOL = {}


# ---------- time ----------
def now():
    return datetime.now(WAT)


def at(hhmm):
    h, m = hhmm.split(":")
    return now().replace(hour=int(h), minute=int(m), second=0, microsecond=0)


def norm(t):
    for a, b in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"')):
        t = t.replace(a, b)
    return " ".join(t.lower().split())


def day_str():
    return now().strftime("%Y-%m-%d")


def now_str():
    return now().strftime("%A %I:%M %p")


# ---------- Gemini (account-assigned pool key, then spare keys) ----------
def key_label(k):
    if k in POOL:
        return "pool %d" % (POOL.index(k) + 1)
    if k in SPARES:
        return "spare %d" % (SPARES.index(k) + 1)
    return "unknown key"


def keys_for(name):
    """Try the account's assigned GEM_KEYS entry, then every GEM_KEY spare in order."""
    out = []
    try:
        i = int(ACCOUNTS.get(name, {}).get("gem", 0))
    except Exception:
        i = 0
    if 1 <= i <= len(POOL):
        out.append(POOL[i - 1])
    out.extend(k for k in SPARES if k not in out)
    return out


def call_key(k, body):
    with KEYS_GUARD:
        if k not in KEY_LOCKS:
            KEY_LOCKS[k] = threading.Lock()
            KEY_LAST[k] = 0.0
        lock = KEY_LOCKS[k]
    with lock:
        wait = 3 - (time.time() - KEY_LAST[k])
        if wait > 0:
            time.sleep(wait)
        try:
            url = GEM_BASE + "/v1beta/models/" + GEM_MODEL + ":generateContent?key=" + k
            req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(req, timeout=60))
        finally:
            KEY_LAST[k] = time.time()


def gem(prompt, max_tokens=300, temp=1.0, name=None, with_meta=False):
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temp}}).encode()
    last = None
    for k in keys_for(name):
        if KEY_COOL.get(k, 0) > time.time():
            continue
        try:
            r = call_key(k, body)
        except urllib.error.HTTPError as ex:
            txt = ex.read().decode("utf8", "ignore")[:500]
            if ex.code in (429, 401, 403) or (ex.code == 400 and "API key" in txt):
                long_off = ex.code != 429 or "PerDay" in txt
                KEY_COOL[k] = time.time() + (3600 if long_off else 90)
                print(name, "gemini key", key_label(k), "refused (HTTP %d), resting it %d min" % (ex.code, 60 if long_off else 2), flush=True)
                last = ex
                continue
            raise
        print(name, "Gemini raw response:", json.dumps(r, ensure_ascii=False), flush=True)
        candidates = r.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini returned no candidate for " + str(name))
        candidate = candidates[0]
        content = candidate.get("content") or {}
        text = "".join(part.get("text", "") for part in content.get("parts", [])).strip()
        reason = candidate.get("finishReason", "UNKNOWN")
        print(name, "Gemini finish reason:", reason, flush=True)
        result = {"text": text, "finish_reason": reason}
        return result if with_meta else text
    raise last or RuntimeError("no Gemini key available for " + str(name))


DANGLING_END = re.compile(
    r"\b(a|an|the|and|but|or|because|so|to|of|for|with|from|that|which|who|when|if|is|are|was|were|has|have|had|probably|just|than|as)\s*[.!?…]*$",
    re.I,
)


def looks_incomplete(text):
    t = text.strip()
    if not t:
        return True
    if t.endswith((",", ":", "—", "–", "-", "…")):
        return True
    return bool(DANGLING_END.search(t))


def complete_generation(prompt, max_tokens=300, temp=1.0, name=None, min_words=8):
    """Retry incomplete generations before sending; retries do not add chat pacing delays."""
    last_text = ""
    budget = max_tokens
    for attempt in range(3):
        result = gem(prompt, max_tokens=budget, temp=temp, name=name, with_meta=True)
        text = result["text"].strip().strip('"').strip()
        reason = result["finish_reason"]
        words = len(text.split())
        # STOP is the normal successful completion reason. Unknown or other
        # finish reasons are not treated as complete user-facing messages.
        incomplete = reason != "STOP" or words < min_words or looks_incomplete(text)
        print(name, "Gemini generation", attempt + 1, "| finish:", reason, "| words:", words,
              "| incomplete:", incomplete, flush=True)
        if not incomplete:
            print(name, "generated message:", text, flush=True)
            return text
        last_text = text
        budget = min(max(budget * 2, 300), 700)
    raise RuntimeError("Gemini repeatedly returned an incomplete message; not sending it: " + last_text[-100:])


def make_theme(persona, past, name=None):
    p = (persona + "\n\nIt is now " + now_str() + " in Nigeria. Pick ONE fresh, specific situation for today's chat, "
         "something that just happened in MY OWN life today and fits who I am and this day of the week. "
         "It must fit this time of day and say roughly when it happened. "
         "It must NOT claim anything about what they said or did, because they will deny what they never did. "
         "Do not repeat or resemble these past ones: " + "; ".join(past) + "\nOutput only the situation in under 25 words.")
    return gem(p, 150, name=name).strip('"').strip()


def opening(persona, theme, name=None):
    p = (persona + "\n\nRight now it is " + now_str() + ". Today's situation: " + theme +
         "\nWrite the first text of the day to them, bringing this up naturally. "
         "At least 8 words, one to three sentences, casual, no emojis. Output only the message.")
    return complete_generation(p, 150, name=name, min_words=8)


# What kind of message to send next. Mixing these keeps the chat from turning into an interrogation.
# name: (min words, max words, instruction)
MOVES = {
    "state": (5, 22, "Make a plain statement: your own take, a joke, or a small thing from your own day that connects to what they just said. Do NOT ask any question."),
    "answer": (4, 24, "They just asked you something. Answer it directly and honestly in your own way first, then you may add a short remark. Do not ignore their question."),
    "short": (3, 8, "Send a very short, casual reaction to what they said, like a quick laugh, a one line comeback, or a short agreement or disagreement. Do NOT ask any question."),
    "own_day": (6, 22, "Mention a small thing happening in your own day that fits today's situation, in your own words. Do NOT ask any question."),
    "question": (6, 18, "Ask ONE short, natural question about something they said or about their day. Keep it plain and specific, not a riddle and not a challenge."),
}
QUESTIONISH = re.compile(r"^\s*(so\s+)?(how|why|what|who|when|where|is|are|do|does|did|can|could|would)\b", re.I)
QUESTION_OPENERS = ("how", "why", "what")


def pick_move(history):
    them = [t for w, t in history if w != "me"]
    mine = [t for w, t in history if w == "me"]
    if them and "?" in them[-1][-200:] and random.random() < 0.6:
        return "answer"
    weights = {"state": 40, "short": 20, "own_day": 20, "question": 20}
    if mine and (mine[-1].strip().endswith("?") or QUESTIONISH.match(mine[-1])):
        weights["question"] = 0  # never two question style messages in a row
    names = list(weights)
    return random.choices(names, [weights[n] for n in names])[0]


def first_word(t):
    w = t.strip().lower().split()
    return w[0].strip("\"'.,!?") if w else ""


def style_ok(text, move, max_words, prev=None):
    t = text.strip()
    # Plain how, why and what questions are fine, but not the same kind of opener twice in a row.
    if prev and first_word(prev) in QUESTION_OPENERS and first_word(t) in QUESTION_OPENERS:
        return False
    if move in ("state", "short", "own_day") and "?" in t:
        return False
    return len(t.split()) <= max_words + 8


def next_message(persona, theme, history, name=None):
    chat = "\n".join(("ME: " if w == "me" else "THEM: ") + t for w, t in history)
    move = pick_move(history)
    prev = next((t for w, t in reversed(history) if w == "me"), None)
    lo, hi, how = MOVES[move]
    prompt = (persona + "\n\nRight now it is " + now_str() + " in Nigeria. Today's situation, which is fixed fact, so never change when it happened or what happened: " + theme +
              "\n\nEverything said so far today:\n" + chat +
              "\n\nWrite my next message. " + how +
              "\nRules: stay fully consistent with every fact already stated in this chat and with the time of day. "
              "Never contradict yourself and never add new details that clash with what you already said. "
              "Write like a real person texting a friend: casual, quick, natural, relaxed grammar, often lowercase, contractions, "
              "no lecturing, no riddles, no clever comparisons, no explaining things to them. "
              "Between %d and %d words, no emojis, no quotes around it. " % (lo, hi) +
              "Do not turn it into a challenge or a riddle. Plain everyday questions are fine. "
              "Respond to what they just said first, before anything else. "
              "If they moved to a new topic, follow it, and do not bring an older topic back unless they do. "
              "Drop anything they have already moved on from, and do not repeat a point, joke or phrase already used today. "
              "Never repeat the situation or any sentence you already wrote earlier today, mention the situation only if it comes up naturally, "
              "and move the chat forward with something new. "
              "Never ask how they work or search, and never argue over who said what earlier. Output only the message text.")
    for i in range(3):
        m = complete_generation(prompt, 300, name=name, min_words=lo)
        if any(b in m.lower() for b in BANNED):
            continue
        if style_ok(m, move, hi, prev) or i == 2:
            print(name, "move:", move, flush=True)
            return m
    raise RuntimeError("Gemini repeatedly returned a banned generic reply; not sending it")


# ---------- state (one Gist file per account) ----------
def load_state(name):
    try:
        st = common.read_file("state_" + name + ".json", None)
    except Exception as e:
        print(name, "state load error:", e, flush=True)
        return None
    if not isinstance(st, dict):
        st = {}
    st.setdefault("days", {})
    return st


def _state_writer():
    """Debounce routine snapshots, throttle Gist PATCHes, and retain failed batches."""
    global STATE_LAST_PATCH
    while True:
        STATE_WAKE.wait()
        # Routine updates debounce; priority changes skip that delay.
        with STATE_LOCK:
            urgent = bool(PRIORITY_STATES)
        if not urgent:
            time.sleep(STATE_FLUSH_INTERVAL)
        STATE_WAKE.clear()
        with STATE_LOCK:
            batch = PENDING_STATES.copy()
            PENDING_STATES.clear()
            PRIORITY_STATES.difference_update(batch)
        if not batch:
            continue

        # Keep routine writes below the configured request rate.
        wait = STATE_MIN_PATCH_INTERVAL - (time.time() - STATE_LAST_PATCH)
        if wait > 0:
            time.sleep(wait)
        payload = {filename: {"content": json.dumps(state)}
                   for filename, state in batch.items()}
        try:
            common._call("PATCH", {"files": payload})
            STATE_LAST_PATCH = time.time()
            print("state batch saved:", ", ".join(sorted(batch)), flush=True)
        except Exception as e:
            detail = ""
            headers = getattr(e, "headers", None)
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            delay = 60
            try:
                if headers and headers.get("Retry-After"):
                    delay = max(1, int(headers.get("Retry-After")))
                elif headers and headers.get("X-RateLimit-Reset"):
                    delay = max(1, int(headers.get("X-RateLimit-Reset")) - int(time.time()) + 2)
            except (TypeError, ValueError):
                pass
            with STATE_LOCK:
                for filename, state in batch.items():
                    PENDING_STATES.setdefault(filename, state)
            print("state batch save failed:", repr(e), "| response:", detail,
                  "| retry in", delay, "seconds", flush=True)
            time.sleep(delay)
            STATE_WAKE.set()


def save_state(name, st, priority=False):
    """Queue the newest snapshot. Priority changes wake the writer immediately."""
    global STATE_WORKER_STARTED
    filename = "state_" + name + ".json"
    snapshot = copy.deepcopy(st)
    with STATE_LOCK:
        PENDING_STATES[filename] = snapshot
        if priority:
            PRIORITY_STATES.add(filename)
        if not STATE_WORKER_STARTED:
            threading.Thread(target=_state_writer, name="gist-state-writer", daemon=True).start()
            STATE_WORKER_STARTED = True
    STATE_WAKE.set()
    return True


def reload_state_if_changed(name, current):
    """Adopt external Gist changes (for example acct.py wake) without clobbering queued writes."""
    filename = "state_" + name + ".json"
    with STATE_LOCK:
        if filename in PENDING_STATES:
            return current
    remote = load_state(name)
    if remote is None:
        return current
    if remote != current:
        print(name, "state refreshed from Gist", flush=True)
        return remote
    return current


def migrate():
    data = common.read_file("accounts.json", None)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("accounts", {})
    if not data["accounts"] and os.environ.get("TG_SESSION"):
        name = os.environ.get("MIGRATE_NAME", "acc11")
        data["accounts"][name] = {
            "enc": common.enc({"api_id": os.environ["TG_API_ID"], "api_hash": os.environ["TG_API_HASH"],
                               "session": os.environ["TG_SESSION"]}),
            "bot": os.environ.get("BOT", "@folkapp_bot"), "persona": common.CARDS["ex_f"],
            "start": "08:30", "end": "13:30", "server": "1", "cap": DEFAULT_CAP,
            "gap": [25, 80], "enabled": True}
        common.write_file("accounts.json", data)
        old = common.read_file("state.json", None)
        if old and common.read_file("state_" + name + ".json", None) is None:
            common.write_file("state_" + name + ".json", old)
        print("migrated the existing account as", name, "(old state.json left untouched)", flush=True)
    return data


# ---------- chat helpers ----------
async def wait_reply(conv):
    try:
        first = (await conv.get_response(timeout=120)).text
    except asyncio.TimeoutError:
        return ""
    parts = [first]
    while True:
        quiet = 90 if CUE.search(parts[-1]) else 35
        try:
            parts.append((await conv.get_response(timeout=quiet)).text)
        except asyncio.TimeoutError:
            break
    return " ".join(p for p in parts if p)


async def trailing_bot(client, bot):
    recent = await client.get_messages(bot, limit=30)
    out = []
    for m in recent:
        if m.out:
            break
        if m.text:
            out.append(m.text)
    return list(reversed(out))


async def refresh_history(client, bot, rec):
    try:
        texts = await trailing_bot(client, bot)
    except Exception as e:
        print("refresh error:", e, flush=True)
        return
    if not texts or not rec["msgs"]:
        return
    joined = " ".join(texts)
    if rec["msgs"][-1][0] == "bot":
        rec["msgs"][-1] = ["bot", joined]
    else:
        rec["msgs"].append(["bot", joined])


def sig(name):
    e = ACCOUNTS.get(name, {})
    return (e.get("enc"), json.dumps(e.get("profile"), sort_keys=True))


def active(name):
    e = ACCOUNTS.get(name)
    return bool(e and e.get("enabled", True) and str(e.get("server", "1")) == SERVER)


# ---------- one day for one account ----------
async def run_day(client, name, st, day):
    e = ACCOUNTS[name]
    persona, bot = e["persona"], e["bot"]
    cap = int(e.get("cap", DEFAULT_CAP))
    gap_lo, gap_hi = e.get("gap", [25, 80])
    rec = st["days"].setdefault(day, {"sent": 0, "theme": "", "msgs": [], "done": False, "why": ""})
    for k, v in st["days"].items():
        if k != day:
            v["msgs"] = []
    if not rec["theme"]:
        if rec["sent"] == 0 and STAGGER_MAX > 0:
            await asyncio.sleep(random.randint(0, STAGGER_MAX))
        past = [v["theme"] for k, v in sorted(st["days"].items()) if v["theme"]]
        rec["theme"] = await asyncio.to_thread(make_theme, persona, past[-30:], name)
        await asyncio.to_thread(save_state, name, st)
    theme = rec["theme"]
    print(name, day, "| theme:", theme, "| sent:", rec["sent"], flush=True)
    if not rec["msgs"]:
        seed = await client.get_messages(bot, limit=2)
        for m in reversed(seed):
            if m.text and m.date.astimezone(WAT).strftime("%Y-%m-%d") == day:
                rec["msgs"].append(["me" if m.out else "bot", m.text])
    fails = 0
    probes = 0
    while rec["sent"] < cap:
        e = ACCOUNTS.get(name)
        if not active(name):
            return
        if now() >= at(e.get("end", "13:30")):
            rec["done"] = True
            rec["why"] = "cutoff"
            await asyncio.to_thread(save_state, name, st, True)
            print(name, "window closed, stopping for today", flush=True)
            return
        STATUS[name] = "%d/%d chatting" % (rec["sent"], cap)
        await refresh_history(client, bot, rec)
        try:
            if rec["msgs"]:
                msg = await asyncio.to_thread(next_message, persona, theme, rec["msgs"], name)
            else:
                msg = await asyncio.to_thread(opening, persona, theme, name)
            fails = 0
        except Exception as ex:
            fails += 1
            print(name, "brain error:", ex, flush=True)
            if fails >= 5:
                await asyncio.sleep(300)
                return
            await asyncio.sleep(20)
            continue
        reply = ""
        sm = None
        try:
            async with client.conversation(bot, timeout=150) as conv:
                sm = await conv.send_message(msg)
                rec["sent"] += 1
                rec["msgs"].append(["me", msg])
                await asyncio.to_thread(save_state, name, st)
                reply = await wait_reply(conv)
        except FloodWaitError as ex:
            print(name, "flood wait", ex.seconds, flush=True)
            await asyncio.sleep(ex.seconds + 5)
            continue
        except Exception as ex:
            print(name, "send error:", ex, flush=True)
            await asyncio.sleep(30)
            continue
        if not reply:
            if sm is None:
                continue
            await asyncio.sleep(600)
            recent = await client.get_messages(bot, limit=5)
            late = [m.text for m in reversed(recent) if not m.out and m.id > sm.id and m.text]
            if late:
                reply = " ".join(late)
            elif probes >= 3:
                rec["done"] = True
                rec["why"] = "silent"
                await asyncio.to_thread(save_state, name, st, True)
                print(name, "still silent after 3 probes, stopping for today", flush=True)
                return
            else:
                probes += 1
                print(name, "bot silent, probe", probes, flush=True)
                continue
        probes = 0
        rec["msgs"].append(["bot", reply])
        await asyncio.to_thread(save_state, name, st)
        print("[%s %d/%d] me: %s" % (name, rec["sent"], cap, msg), flush=True)
        print("        bot: %s" % reply, flush=True)
        hit = [p for p in NOTICE_PARTS if p in norm(reply)]
        if hit:
            rec["sent"] -= 1
            rec["done"] = True
            rec["why"] = "notice"
            await asyncio.to_thread(save_state, name, st, True)
            print(name, "limit notice received (matched: " + hit[0] + "), the refused text is not counted | accepted today:", rec["sent"], "| stopping for today", flush=True)
            return
        gap = random.randint(int(gap_lo), int(gap_hi))
        if random.random() < 0.05:
            gap = random.randint(180, 360)
        await asyncio.sleep(gap)
    rec["done"] = True
    rec["why"] = "cap"
    await asyncio.to_thread(save_state, name, st, True)
    print(name, "reached the daily cap of", cap, flush=True)


# ---------- one account, all days ----------
def tg_label(me):
    """Public name of the logged in Telegram account: @username, else the display name."""
    if not me:
        return ""
    if getattr(me, "username", None):
        return "@" + me.username
    return " ".join(x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x)


async def run_account(name):
    e = ACCOUNTS[name]
    sig_now = sig(name)
    creds = common.dec(e["enc"])
    client = TelegramClient(StringSession(creds["session"]), int(creds["api_id"]), creds["api_hash"],
                            **common.client_args(e.get("profile")))
    await client.connect()
    try:
        if not await client.is_user_authorized():
            STATUS[name] = "needs login"
            print(name, "session not authorized, make a new login", flush=True)
            while active(name) and sig(name) == sig_now:
                await asyncio.sleep(60)
            return
        st = None
        while st is None:
            st = await asyncio.to_thread(load_state, name)
            if st is None:
                await asyncio.sleep(20)
        if not isinstance(st, dict) or "days" not in st:
            st = {"days": {}}
            await asyncio.to_thread(save_state, name, st, True)
        print(name, "ready", flush=True)
        # Record which Telegram account this is, so acct.py list can show it without logging in a second time.
        try:
            label = tg_label(await client.get_me())
            if label and st.get("tg") != label:
                st["tg"] = label
                await asyncio.to_thread(save_state, name, st)
        except Exception as ex:
            print(name, "could not read its Telegram name:", repr(ex), flush=True)
        last_state_reload = time.time()
        while active(name) and sig(name) == sig_now:
            if time.time() - last_state_reload >= STATE_RELOAD_INTERVAL:
                st = await asyncio.to_thread(reload_state_if_changed, name, st)
                last_state_reload = time.time()
            e = ACCOUNTS[name]
            cap = int(e.get("cap", DEFAULT_CAP))
            day = day_str()
            rec = st["days"].get(day)
            finished = bool(rec and (rec.get("done") or rec.get("sent", 0) >= cap))
            start, end = at(e.get("start", "08:30")), at(e.get("end", "13:30"))
            if start <= now() < end and not finished:
                await run_day(client, name, st, day)
            elif finished:
                STATUS[name] = "%d/%d done" % (rec.get("sent", 0), cap)
            else:
                STATUS[name] = "waiting for " + e.get("start", "08:30")
            await asyncio.sleep(IDLE)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def account_loop(name):
    while active(name):
        try:
            await run_account(name)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            STATUS[name] = "error, retrying"
            print(name, "account error:", repr(ex), flush=True)
            await asyncio.sleep(60)
    STATUS[name] = "off"


async def manager(tasks):
    while True:
        try:
            data = await asyncio.to_thread(common.read_file, "accounts.json", None)
            if isinstance(data, dict):
                fresh = dict(data.get("accounts", {}))
                ACCOUNTS.clear()
                ACCOUNTS.update(fresh)
        except Exception as ex:
            print("accounts reload error:", ex, flush=True)
        for name in list(ACCOUNTS):
            if active(name) and (name not in tasks or tasks[name].done()):
                tasks[name] = asyncio.create_task(account_loop(name))
        await asyncio.sleep(RELOAD)


# ---------- status line for the pings ----------
def mem_mb():
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


async def mem_log():
    while True:
        print("memory:", mem_mb(), "MB, accounts running:", sum(1 for n in ACCOUNTS if active(n)), flush=True)
        await asyncio.sleep(1800)


class Door(BaseHTTPRequestHandler):
    def _send(self, head_only):
        parts = ["ok", now().strftime("%a %H:%M"), "mem %dMB" % mem_mb()]
        for n in sorted(STATUS):
            parts.append("%s %s" % (n, STATUS[n]))
        body = " | ".join(parts).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self):
        self._send(False)

    def do_HEAD(self):
        self._send(True)

    def log_message(self, *a):
        pass


def serve():
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Door).serve_forever()


async def main():
    threading.Thread(target=serve, daemon=True).start()
    missing = [k for k in NEEDED if not os.environ.get(k)]
    if missing:
        STATUS["setup"] = "missing settings: " + ", ".join(missing)
        print("missing settings:", ", ".join(missing), flush=True)
        while True:
            await asyncio.sleep(3600)
    data = None
    while data is None:
        try:
            data = await asyncio.to_thread(migrate)
        except Exception as ex:
            print("startup error:", ex, flush=True)
            await asyncio.sleep(20)
    ACCOUNTS.update(data["accounts"])
    print("host ready, server", SERVER, "| accounts:", ", ".join(sorted(ACCOUNTS)) or "none", flush=True)
    print("gemini keys: pool", len(POOL), "| spares", len(SPARES), "| unique total", len(ALL_KEYS), flush=True)
    asyncio.create_task(mem_log())
    await manager({})


asyncio.run(main())
