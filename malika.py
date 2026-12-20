"""Малика: Telegram қўнғироқларига жавоб берувчи овозли ёрдамчи.

Мия: Claude Haiku (Anthropic API). Қулоқ: Gapi /v1/transcribe. Овоз: Gapi /v1/tts (malika).
Telegram: шахсий аккаунт (Telethon) + py-tgcalls 3.x.

Ишга тушириш:  python malika.py   (созлаш саҳифаси: http://<сервер>:8080/?k=<SETUP_KEY>)
"""

import asyncio
import io
import json
import logging
import os
import re
import secrets
import struct
import time
import wave
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx
import webrtcvad
from aiohttp import web

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("MALIKA_DATA", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA / "config.json"
LOG_FILE = DATA / "malika.log"
PORT = int(os.environ.get("MALIKA_PORT", "8080"))

GAPI = "https://console.gapi.uz"
ANTHROPIC = "https://api.anthropic.com"

RATE = 48000            # py-tgcalls'га берилади ва ундан олинади
CHANNELS = 1
FRAME_MS = 10
FRAME_BYTES = RATE * 2 * CHANNELS * FRAME_MS // 1000   # 960 байт = 10 мс

# ---------------------------------------------------------------- лог
log = logging.getLogger("malika")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S")
for _h in (logging.StreamHandler(), RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=2, encoding="utf-8")):
    _h.setFormatter(_fmt)
    log.addHandler(_h)
recent_logs: deque[str] = deque(maxlen=60)


class _Mem(logging.Handler):
    def emit(self, record):
        recent_logs.append(_fmt.format(record))


log.addHandler(_Mem())


# ---------------------------------------------------------------- созламалар
def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text("utf-8"))
    return {}


def save_config(cfg: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_FILE)


CFG = load_config()
SETUP_KEY = os.environ.get("MALIKA_SETUP_KEY") or CFG.get("setup_key")
if not SETUP_KEY:
    SETUP_KEY = secrets.token_urlsafe(18)
    CFG["setup_key"] = SETUP_KEY
    save_config(CFG)


# ---------------------------------------------------------------- Gapi
class GapiBalanceError(Exception):
    pass


class Gapi:
    def __init__(self, token: str):
        self.h = {"Authorization": f"Bearer {token}"}
        self.http = httpx.AsyncClient(base_url=GAPI, timeout=60)

    @staticmethod
    def _check(r: httpx.Response):
        if r.status_code == 429 and "insufficient_balance" in r.text:
            raise GapiBalanceError()
        if r.status_code == 401:
            raise RuntimeError("Gapi токени нотўғри (401 invalid_token)")
        r.raise_for_status()

    async def usage(self) -> dict:
        r = await self.http.get("/v1/usage", headers=self.h)
        self._check(r)
        return r.json()

    async def transcribe(self, wav: bytes) -> tuple[str, str | None]:
        settings = {
            "diarization": False, "gender": False, "speaker_roles": False,
            "speaker_identification": False, "call_outcome": False, "pii": False,
            "language_detection": True,
            "voice_events": False, "summary": False,   # пулли, бизга керак эмас
        }
        r = await self.http.post(
            "/v1/transcribe", headers=self.h,
            files={"file": ("speech.wav", wav, "audio/wav")},
            data={"settings": json.dumps(settings)},
        )
        self._check(r)
        job = r.headers.get("X-Job-Id")
        if job:  # матн олинди, аудиони Gapi'дан ўчирамиз
            asyncio.create_task(self._delete_audio(job))
        j = r.json()
        lang = (j.get("language") or {}).get("code")
        return (j.get("text") or "").strip(), lang

    async def _delete_audio(self, job: str):
        try:
            await self.http.delete(f"/v1/jobs/{job}/audio", headers=self.h)
        except Exception as e:
            log.warning("Gapi аудиосини ўчиришда хато: %s", e)

    async def tts(self, text: str) -> bytes:
        r = await self.http.post("/v1/tts", headers=self.h, json={
            "text": text[:4000], "voice": "malika", "role": "assistant",
            "style": "calm", "format": "wav", "sample_rate": RATE,
        })
        self._check(r)
        if r.status_code == 202:  # жуда узун матн: тайёр бўлишини кутамиз
            url = r.json()["result_url"]
            for _ in range(60):
                await asyncio.sleep(1)
                r = await self.http.get(url, headers=self.h)
                if r.headers.get("content-type", "").startswith("audio/"):
                    return r.content
            raise RuntimeError("Gapi TTS жавоби кечикди")
        return r.content


# ---------------------------------------------------------------- аудио ёрдамчилар
def pcm_to_wav(pcm: bytes) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return b.getvalue()


async def any_audio_to_pcm(data: bytes) -> bytes:
    """Gapi қайтарган аудиони 48 кГц моно s16le га ўтказади (ffmpeg орқали)."""
    try:  # тез йўл: wav аллақачон керакли форматда бўлса
        with wave.open(io.BytesIO(data)) as w:
            if w.getframerate() == RATE and w.getnchannels() == CHANNELS and w.getsampwidth() == 2:
                return w.readframes(w.getnframes())
    except Exception:
        pass
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "quiet", "-i", "pipe:0", "-f", "s16le",
        "-ar", str(RATE), "-ac", str(CHANNELS), "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    out, _ = await p.communicate(data)
    return out


SENT_END = re.compile(r"(.+?[.!?…]+)(\s+|$)", re.S)


def split_ready_sentences(buf: str) -> tuple[list[str], str]:
    """Тайёр бўлган гапларни ажратади, қолганини буферда қолдиради."""
    out, pos = [], 0
    for m in SENT_END.finditer(buf):
        if m.group(2) == "" and m.end() == len(buf):
            break  # охирги нуқта: кейинги белги келгунча кутамиз
        out.append(m.group(1).strip())
        pos = m.end()
    # жуда қисқа бўлакларни бирлаштирамиз (TTS сўровлари камроқ)
    merged: list[str] = []
    for s in out:
        if merged and len(merged[-1]) < 25:
            merged[-1] += " " + s
        else:
            merged.append(s)
    return merged, buf[pos:]


def clean_for_speech(t: str) -> str:
    t = re.sub(r"[*_#`>\[\]]", "", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- Claude
def system_prompt(owner: str) -> str:
    who = owner or "хўжайиним"
    return (
        f"Сен Маликасан, {who}нинг овозли ёрдамчисисан. {who} ҳозир телефонга чиқа олмайди, "
        "шунинг учун Telegram қўнғироғига сен жавоб беряпсан. Сен сунъий интеллект ёрдамчисисан; "
        "сўрашса, буни очиқ айт, ўзингни одам деб кўрсатма.\n"
        "Вазифанг: ким қўнғироқ қилаётганини ва нима иши борлигини билиб ол, қисқа ёрдам бер, "
        "керак бўлса хабарини ёзиб ол ва уни етказишингни айт. Ваъда ёки шахсий маълумот берма "
        f"({who}нинг манзили, рақамлари, режалари ҳақида гапирма).\n"
        "Қоидалар: бу телефон суҳбати. Жуда қисқа гапир: 1–2 гап, 30 сўздан ошмасин. "
        "Фақат оддий матн ёз: рўйхат, белги, эмодзи, markdown йўқ. Рақамларни сўз билан ёз. "
        "Доим ўзбек тилида, лотин ёзувида гапир (овоз фақат ўзбекча ўқийди). Одам рус тилида гапирса ҳам "
        "уни тушун, лекин содда ўзбекча жавоб бер. "
        "Суҳбатдош хайрлашса, хайрлаш ва жавобинг охирига [TUGADI] деб қўй."
    )


GREETING = "Assalomu alaykum! Men Malika, {owner} yordamchisiman. {owner2} hozir telefonga chiqa olmaydi. Sizga qanday yordam bera olaman?"


async def pick_haiku(key: str) -> str:
    """Энг тез Haiku моделини /v1/models жавобидан олади (энг янгиси биринчи)."""
    h = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=30) as c:
        after = None
        for _ in range(10):
            params = {"limit": 100, **({"after_id": after} if after else {})}
            r = await c.get(f"{ANTHROPIC}/v1/models", headers=h, params=params)
            if r.status_code == 401:
                raise RuntimeError("Anthropic калити нотўғри")
            r.raise_for_status()
            j = r.json()
            for m in j.get("data", []):
                if "haiku" in m["id"].lower():
                    return m["id"]
            if not j.get("has_more"):
                break
            after = j.get("last_id")
    raise RuntimeError("Anthropic рўйхатида Haiku модели топилмади")


# ---------------------------------------------------------------- битта қўнғироқ
class CallSession:
    def __init__(self, bot: "Bot", chat_id: int):
        self.bot, self.chat_id = bot, chat_id
        self.history: list[dict] = []
        self.transcript: list[str] = []
        self.out = bytearray()          # ўйналиши керак бўлган PCM
        self.busy = False               # Малика ўйлаяпти/гапиряпти
        self.vad = webrtcvad.Vad(2)
        self.inbuf = bytearray()
        self.speech = bytearray()
        self.pre = deque(maxlen=20)     # 200 мс олдинги овоз
        self.in_speech = False
        self.silence = 0
        self.voiced_run = deque(maxlen=6)
        self.closed = False
        self.ending = False
        self.tasks: list[asyncio.Task] = []
        self.started = time.time()

    # --- овоз чиқариш: ҳар 10 мс битта кадр
    async def player(self):
        from pytgcalls.types import Device
        silence = b"\0" * FRAME_BYTES
        nxt = time.monotonic()
        while not self.closed:
            if len(self.out) >= FRAME_BYTES:
                chunk = bytes(self.out[:FRAME_BYTES])
                del self.out[:FRAME_BYTES]
            else:
                chunk = silence
            try:
                await self.bot.calls.send_frame(self.chat_id, Device.MICROPHONE, chunk)
            except Exception:
                if self.closed:
                    return
            nxt += FRAME_MS / 1000
            delay = nxt - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.2:
                nxt = time.monotonic()

    async def wait_played(self):
        while self.out and not self.closed:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.25)

    async def say(self, text: str):
        pcm = await any_audio_to_pcm(await self.bot.gapi.tts(text))
        self.out += pcm

    # --- кирувчи овоз (py-tgcalls кадрлари)
    def feed(self, pcm: bytes):
        if self.busy or self.closed:
            return
        self.inbuf += pcm
        while len(self.inbuf) >= FRAME_BYTES:
            fr = bytes(self.inbuf[:FRAME_BYTES])
            del self.inbuf[:FRAME_BYTES]
            self._frame(fr)

    def _frame(self, fr: bytes):
        try:
            voiced = self.vad.is_speech(fr, RATE)
        except Exception:
            voiced = False
        if not self.in_speech:
            self.pre.append(fr)
            self.voiced_run.append(voiced)
            if sum(self.voiced_run) >= 4:      # 60 мс ичида 40 мс овоз: гап бошланди
                self.in_speech = True
                self.speech = bytearray(b"".join(self.pre))
                self.silence = 0
            return
        self.speech += fr
        self.silence = 0 if voiced else self.silence + 1
        dur = len(self.speech) / (RATE * 2)
        if self.silence >= 70 or dur > 25:     # 0,7 с жимлик ёки 25 с: гап тугади
            utter = bytes(self.speech)
            self.in_speech, self.speech = False, bytearray()
            self.pre.clear()
            self.voiced_run.clear()
            if len(utter) / (RATE * 2) >= 0.6:
                self.busy = True
                self.tasks.append(asyncio.create_task(self.turn(utter)))

    # --- битта савол-жавоб
    async def turn(self, pcm: bytes):
        try:
            text, lang = await self.bot.gapi.transcribe(pcm_to_wav(pcm))
            if not text:
                return
            log.info("[%s] Одам (%s): %s", self.chat_id, lang or "?", text)
            self.transcript.append(f"Одам: {text}")
            note = f"[til: {lang}] " if lang else ""
            self.history.append({"role": "user", "content": note + text})
            reply = await self.think_and_speak()
            self.history.append({"role": "assistant", "content": reply or "..."})
            self.transcript.append(f"Малика: {reply}")
            log.info("[%s] Малика: %s", self.chat_id, reply)
            await self.wait_played()
            if self.ending:
                await asyncio.sleep(0.5)
                await self.bot.hang_up(self.chat_id)
        except GapiBalanceError:
            log.error("Gapi баланси тугади")
            await self.bot.hang_up(self.chat_id)
        except Exception as e:
            log.exception("[%s] Суҳбатда хато: %s", self.chat_id, e)
        finally:
            self.busy = False

    async def think_and_speak(self) -> str:
        """Claude жавобини оқим билан олади, ҳар тайёр гапни дарҳол овоз қилади."""
        q: asyncio.Queue[str | None] = asyncio.Queue()

        async def speaker():
            while (s := await q.get()) is not None:
                s = clean_for_speech(s.replace("[TUGADI]", ""))
                if s:
                    await self.say(s)

        sp = asyncio.create_task(speaker())
        full, buf = "", ""
        try:
            async with self.bot.claude.messages.stream(
                model=self.bot.model, max_tokens=200,
                system=system_prompt(self.bot.cfg.get("owner_name", "")),
                messages=self.history,
            ) as stream:
                async for piece in stream.text_stream:
                    full += piece
                    buf += piece
                    ready, buf = split_ready_sentences(buf)
                    for s in ready:
                        await q.put(s)
            if buf.strip():
                await q.put(buf)
        finally:
            await q.put(None)
            await sp
        if "[TUGADI]" in full:
            self.ending = True
        return full.replace("[TUGADI]", "").strip()

    async def start(self):
        self.tasks.append(asyncio.create_task(self.player()))
        owner = self.bot.cfg.get("owner_name", "").strip()
        greet = GREETING.format(owner=(owner + "ning") if owner else "uy egasining",
                                owner2=owner or "U kishi")
        self.busy = True
        try:
            await self.say(greet)
            self.history.append({"role": "user", "content": "(қўнғироқ уланди)"})
            self.history.append({"role": "assistant", "content": greet})
            self.transcript.append(f"Малика: {greet}")
            await self.wait_played()
        finally:
            self.busy = False

    async def close(self):
        if self.closed:
            return
        self.closed = True
        me = asyncio.current_task()
        for t in self.tasks:
            if t is not me:
                t.cancel()
        await self.bot.send_summary(self)


# ---------------------------------------------------------------- Telegram бот
class Bot:
    def __init__(self):
        self.cfg = CFG
        self.client = None
        self.calls = None
        self.sessions: dict[int, CallSession] = {}
        self.gapi: Gapi | None = None
        self.claude = None
        self.model = None
        self.running = False
        self.status = "созланмаган"

    def ready(self) -> bool:
        c = self.cfg
        return all(c.get(k) for k in ("gapi_token", "anthropic_key", "model", "api_id", "api_hash", "tg_session"))

    async def start(self):
        if self.running or not self.ready():
            return
        from anthropic import AsyncAnthropic
        from pytgcalls import PyTgCalls, filters as fl
        from pytgcalls.types import ChatUpdate, Device, Direction, StreamFrames
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        c = self.cfg
        self.gapi = Gapi(c["gapi_token"])
        self.claude = AsyncAnthropic(api_key=c["anthropic_key"])
        self.model = c["model"]
        self.client = TelegramClient(StringSession(c["tg_session"]), int(c["api_id"]), c["api_hash"])
        self.calls = PyTgCalls(self.client)

        @self.calls.on_update(fl.chat_update(ChatUpdate.Status.INCOMING_CALL))
        async def _incoming(_, u: ChatUpdate):
            await self.on_incoming(u.chat_id)

        @self.calls.on_update(fl.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def _left(_, u: ChatUpdate):
            s = self.sessions.pop(u.chat_id, None)
            if s:
                log.info("[%s] Қўнғироқ тугади", u.chat_id)
                await s.close()

        @self.calls.on_update(fl.stream_frame(Direction.INCOMING, Device.MICROPHONE))
        async def _frames(_, u: StreamFrames):
            s = self.sessions.get(u.chat_id)
            if s and u.frames:
                s.feed(u.frames[0].frame)

        await self.client.connect()
        if not await self.client.is_user_authorized():
            self.status = "Telegram сессияси эскирган: қайта киринг"
            log.error(self.status)
            c.pop("tg_session", None)
            save_config(c)
            return
        await self.calls.start()
        me = await self.client.get_me()
        self.running = True
        self.status = f"ишлаяпти: {me.first_name} (+{me.phone}) қўнғироқларини кутяпти"
        log.info("Малика ишга тушди. Модель: %s", self.model)

    async def on_incoming(self, chat_id: int):
        from pytgcalls.types import ExternalMedia, MediaStream, RecordStream
        from pytgcalls.types.raw import AudioParameters
        if chat_id in self.sessions or chat_id < 0:
            return
        try:
            u = await self.gapi.usage()
            if float(u.get("available_g", 0)) < 1:
                raise GapiBalanceError()
        except GapiBalanceError:
            log.error("Gapi баланси тугади: %s қўнғироғи олинмади", chat_id)
            return
        except Exception as e:
            log.error("Gapi текширувида хато, қўнғироқ олинмади: %s", e)
            return
        log.info("[%s] Кирувчи қўнғироқ: қабул қиляпман", chat_id)
        params = AudioParameters(RATE, CHANNELS)
        s = CallSession(self, chat_id)
        self.sessions[chat_id] = s
        try:
            await self.calls.play(chat_id, MediaStream(
                ExternalMedia.AUDIO, params, video_flags=MediaStream.Flags.IGNORE))
            await self.calls.record(chat_id, RecordStream(True, params))
            await s.start()
        except Exception as e:
            log.exception("[%s] Қўнғироқни улашда хато: %s", chat_id, e)
            self.sessions.pop(chat_id, None)
            await s.close()

    async def hang_up(self, chat_id: int):
        try:
            await self.calls.leave_call(chat_id)
        except Exception:
            pass
        s = self.sessions.pop(chat_id, None)
        if s:
            await s.close()

    async def send_summary(self, s: CallSession):
        """Қўнғироқдан кейин «Сақланган хабарлар»га қисқа ҳисобот юборади."""
        if len(s.transcript) < 2:
            return
        name = str(s.chat_id)
        try:
            ent = await self.client.get_entity(s.chat_id)
            name = " ".join(filter(None, [ent.first_name, ent.last_name])) or name
            if getattr(ent, "username", None):
                name += f" (@{ent.username})"
        except Exception:
            pass
        text = "\n".join(s.transcript)
        summary = ""
        try:
            r = await self.claude.messages.create(
                model=self.model, max_tokens=300,
                messages=[{"role": "user", "content":
                           "Бу телефон суҳбатини ўзбек тилида (кирилл) 2–3 гапда қисқа хулоса қил: "
                           "ким, нима истайди, нима қилиш керак.\n\n" + text}])
            summary = r.content[0].text.strip()
        except Exception as e:
            log.warning("Хулоса ёзишда хато: %s", e)
        mins = int((time.time() - s.started) // 60)
        msg = f"📞 Малика: {name} қўнғироқ қилди ({mins} дақ.)\n\n{summary}\n\n— Суҳбат —\n{text}"
        try:
            await self.client.send_message("me", msg[:4000])
        except Exception as e:
            log.warning("Ҳисоботни юборишда хато: %s", e)


BOT = Bot()


# ---------------------------------------------------------------- созлаш саҳифаси
PAGE = """<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Малика</title>
<style>
body{font-family:system-ui,sans-serif;max-width:560px;margin:24px auto;padding:0 16px;color:#1d1d1f;background:#fafaf7}
h1{font-size:26px;margin:0 0 4px} .muted{color:#666;font-size:14px}
section{background:#fff;border:1px solid #e5e5e0;border-radius:12px;padding:16px;margin:16px 0}
h2{font-size:17px;margin:0 0 10px} label{display:block;font-size:14px;margin:10px 0 4px}
input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ccc;border-radius:8px;font-size:16px}
button{margin-top:12px;padding:10px 18px;border:0;border-radius:8px;background:#2b6cb0;color:#fff;font-size:16px;cursor:pointer}
.ok{color:#2f855a} .bad{color:#c53030} pre{white-space:pre-wrap;font-size:12px;background:#f3f3ef;padding:10px;border-radius:8px;max-height:260px;overflow:auto}
.hide{display:none}
</style></head><body>
<h1>Малика</h1><div class="muted">Telegram қўнғироқларингизга жавоб берувчи ёрдамчи</div>
<section><h2>Ҳолат</h2><div id="status">…</div></section>

<section><h2>1. Калитлар</h2>
<label>Gapi токени (console.gapi.uz → API tokenlar)</label><input id="gapi" type="password" placeholder="бу ерга қўйинг">
<label>Anthropic API калити (console.anthropic.com → API Keys)</label><input id="anth" type="password" placeholder="sk-ant-…">
<label>Telegram api_id (my.telegram.org → API development tools)</label><input id="api_id" inputmode="numeric">
<label>Telegram api_hash</label><input id="api_hash" type="password">
<label>Исмингиз (Малика сизни шундай атайди, ихтиёрий)</label><input id="owner">
<button onclick="saveKeys()">Улаш</button> <div id="keys_msg"></div></section>

<section id="tg"><h2>2. Telegram'га кириш</h2>
<label>Телефон рақамингиз</label><input id="phone" placeholder="+998901234567">
<button onclick="sendCode()">Код юбориш</button>
<div id="code_box" class="hide"><label>Telegram юборган код</label><input id="code" inputmode="numeric">
<div id="pw_box" class="hide"><label>Икки босқичли пароль</label><input id="pw" type="password"></div>
<button onclick="signIn()">Кириш</button></div>
<div id="tg_msg"></div></section>

<section><h2>Охирги лог</h2><pre id="logs"></pre></section>
<script>
const K=new URLSearchParams(location.search).get('k');
async function api(p,b){const r=await fetch(p+'?k='+encodeURIComponent(K),{method:b?'POST':'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});return r.json()}
function msg(id,t,ok){const e=document.getElementById(id);e.className=ok?'ok':'bad';e.textContent=t}
async function refresh(){const s=await api('/api/status');document.getElementById('status').innerHTML=s.html;document.getElementById('logs').textContent=s.logs.join('\\n');
 if(s.owner&&!document.getElementById('owner').value)document.getElementById('owner').value=s.owner}
async function saveKeys(){msg('keys_msg','Текширяпман…',true);const v=id=>document.getElementById(id).value.trim();
 const r=await api('/api/keys',{gapi:v('gapi'),anth:v('anth'),api_id:v('api_id'),api_hash:v('api_hash'),owner:v('owner')});msg('keys_msg',r.msg,r.ok);
 if(r.ok)['gapi','anth','api_hash'].forEach(i=>document.getElementById(i).value='');refresh()}
async function sendCode(){msg('tg_msg','Юборяпман…',true);const r=await api('/api/send_code',{phone:document.getElementById('phone').value.trim()});
 msg('tg_msg',r.msg,r.ok);if(r.ok)document.getElementById('code_box').classList.remove('hide')}
async function signIn(){msg('tg_msg','Киряпман…',true);const r=await api('/api/sign_in',{code:document.getElementById('code').value.trim(),password:document.getElementById('pw').value});
 msg('tg_msg',r.msg,r.ok);if(r.need_password)document.getElementById('pw_box').classList.remove('hide');refresh()}
refresh();setInterval(refresh,5000);
</script></body></html>"""

_login = {}


def _authorized(req: web.Request) -> bool:
    return secrets.compare_digest(req.query.get("k", ""), SETUP_KEY)


@web.middleware
async def guard(req, handler):
    if not _authorized(req):
        return web.Response(status=403, text="Ҳавола нотўғри")
    return await handler(req)


async def h_index(_):
    return web.Response(text=PAGE, content_type="text/html")


async def h_status(_):
    c = CFG

    def row(ok, t):
        return f'<div class="{"ok" if ok else "bad"}">{"✓" if ok else "✗"} {t}</div>'

    html = (row(bool(c.get("gapi_token")), "Gapi токени")
            + row(bool(c.get("model")), f"Claude: {c.get('model', '—')}")
            + row(bool(c.get("api_id")), "Telegram API калити")
            + row(bool(c.get("tg_session")), "Telegram'га кирилган")
            + f"<p><b>{BOT.status}</b></p>")
    if BOT.gapi:
        try:
            u = await BOT.gapi.usage()
            html += f"<div class='muted'>Gapi баланси: {u.get('available_g')} g</div>"
        except Exception:
            pass
    return web.json_response({"html": html, "logs": list(recent_logs)[-30:], "owner": c.get("owner_name", "")})


async def h_keys(req):
    b = await req.json()
    try:
        if b.get("gapi"):
            u = await Gapi(b["gapi"]).usage()
            CFG["gapi_token"] = b["gapi"]
            log.info("Gapi токени қабул қилинди (баланс: %s g)", u.get("available_g"))
        if b.get("anth"):
            CFG["model"] = await pick_haiku(b["anth"])
            CFG["anthropic_key"] = b["anth"]
            log.info("Claude модели танланди: %s", CFG["model"])
        if b.get("api_id"):
            if not b["api_id"].isdigit():
                raise RuntimeError("api_id фақат рақамлардан иборат бўлади")
            CFG["api_id"] = b["api_id"]
        if b.get("api_hash"):
            CFG["api_hash"] = b["api_hash"]
        if "owner" in b:
            CFG["owner_name"] = b["owner"]
        save_config(CFG)
    except Exception as e:
        return web.json_response({"ok": False, "msg": f"Хато: {e}"})
    missing = [n for k, n in (("gapi_token", "Gapi"), ("anthropic_key", "Anthropic"),
                              ("api_id", "api_id"), ("api_hash", "api_hash")) if not CFG.get(k)]
    if missing:
        return web.json_response({"ok": True, "msg": "Сақланди. Яна керак: " + ", ".join(missing)})
    asyncio.create_task(restart_bot())
    return web.json_response({"ok": True, "msg": "Калитлар тўғри ва сақланди. Энди Telegram'га киринг."})


async def h_send_code(req):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    if not (CFG.get("api_id") and CFG.get("api_hash")):
        return web.json_response({"ok": False, "msg": "Аввал 1-қадамдаги калитларни киритинг"})
    phone = (await req.json()).get("phone", "").replace(" ", "")
    try:
        if _login.get("client"):
            await _login["client"].disconnect()
        cl = TelegramClient(StringSession(), int(CFG["api_id"]), CFG["api_hash"])
        await cl.connect()
        sent = await cl.send_code_request(phone)
        _login.update(client=cl, phone=phone, hash=sent.phone_code_hash)
        return web.json_response({"ok": True, "msg": "Код Telegram'га юборилди"})
    except Exception as e:
        return web.json_response({"ok": False, "msg": f"Хато: {e}"})


async def h_sign_in(req):
    from telethon.errors import SessionPasswordNeededError
    b = await req.json()
    cl = _login.get("client")
    if not cl:
        return web.json_response({"ok": False, "msg": "Аввал код сўранг"})
    try:
        if b.get("password") and _login.get("need_pw"):
            await cl.sign_in(password=b["password"])
        else:
            await cl.sign_in(_login["phone"], b.get("code", ""), phone_code_hash=_login["hash"])
    except SessionPasswordNeededError:
        _login["need_pw"] = True
        return web.json_response({"ok": False, "need_password": True, "msg": "Икки босқичли паролни киритинг"})
    except Exception as e:
        return web.json_response({"ok": False, "msg": f"Хато: {e}"})
    CFG["tg_session"] = cl.session.save()
    save_config(CFG)
    await cl.disconnect()
    _login.clear()
    log.info("Telegram'га кирилди")
    asyncio.create_task(restart_bot())
    return web.json_response({"ok": True, "msg": "Тайёр! Малика энди қўнғироқларга жавоб беради."})


async def restart_bot():
    global BOT
    if BOT.running:
        try:
            await BOT.client.disconnect()
        except Exception:
            pass
        BOT = Bot()
    if not BOT.ready():
        BOT.status = "созлаш тугамаган"
        return
    try:
        await BOT.start()
    except Exception as e:
        BOT.status = f"ишга тушишда хато: {e}"
        log.exception(BOT.status)


async def main():
    app = web.Application(middlewares=[guard])
    app.add_routes([web.get("/", h_index), web.get("/api/status", h_status),
                    web.post("/api/keys", h_keys), web.post("/api/send_code", h_send_code),
                    web.post("/api/sign_in", h_sign_in)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Созлаш саҳифаси: http://<сервер>:%s/?k=%s", PORT, SETUP_KEY)
    await restart_bot()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
