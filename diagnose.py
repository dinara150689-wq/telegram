"""Малика диагностикаси: сервер Маликани ишлатишга тайёрми?

Ишлатиш:  python3 diagnose.py
Ҳеч қандай калит юбормайди ва пул сарфламайди.
"""

import importlib
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

OK, BAD, WARN = "✅", "❌", "⚠️ "
problems = 0


def line(mark, text, hint=""):
    global problems
    if mark == BAD:
        problems += 1
    print(f"{mark} {text}" + (f"\n     → {hint}" if hint else ""))


def http_status(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "malika-diagnose"})
        with urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return f"{type(e).__name__}"


print("== 1. Компьютер")
line(OK if platform.system() == "Linux" else BAD, f"Тизим: {platform.system()} {platform.machine()}",
     "" if platform.system() == "Linux" else "Малика Линукс серверда ишлайди (Ubuntu 22.04/24.04 ёки Debian 12)")
try:
    mem = int(open("/proc/meminfo").read().split()[1]) // 1024
    line(OK if mem >= 900 else WARN, f"Хотира: {mem} МБ", "" if mem >= 900 else "Камида 1 ГБ тавсия этилади")
except Exception:
    pass
v = sys.version_info
line(OK if (3, 10) <= v[:2] <= (3, 13) else BAD, f"Python {v.major}.{v.minor}",
     "" if (3, 10) <= v[:2] <= (3, 13) else "Python 3.10–3.13 керак")
line(OK if shutil.which("ffmpeg") else BAD, "ffmpeg", "" if shutil.which("ffmpeg") else "sudo apt-get install -y ffmpeg")
systemd = Path("/run/systemd/system").exists()
line(OK if systemd else WARN, "systemd (доим ишлаб туриш учун)",
     "" if systemd else "systemd йўқ: бу вақтинча муҳит ёки контейнер; Малика ўчиб қолади")

print("\n== 2. Python кутубхоналари")
for mod, pkg in [("pytgcalls", "py-tgcalls"), ("ntgcalls", "ntgcalls"), ("telethon", "Telethon"),
                 ("anthropic", "anthropic"), ("httpx", "httpx"), ("aiohttp", "aiohttp"),
                 ("webrtcvad", "webrtcvad-wheels")]:
    try:
        m = importlib.import_module(mod)
        line(OK, f"{pkg} {getattr(m, '__version__', '')}".strip())
    except Exception:
        line(BAD, f"{pkg} ўрнатилмаган", "sudo bash install.sh (ёки pip install -r requirements.txt)")

print("\n== 3. Интернет")
for name, url, good in [("Gapi (эшитиш ва овоз)", "https://console.gapi.uz/v1/usage", {401}),
                        ("Claude API (мия)", "https://api.anthropic.com/v1/models", {401}),
                        ("Telegram сайти", "https://my.telegram.org", {200, 302})]:
    st = http_status(url)
    line(OK if st in good else BAD, f"{name}: {st}", "" if st in good else "Бу манзилга уланиб бўлмаяпти (тармоқ ёки фаервол)")
try:
    socket.create_connection(("149.154.167.50", 443), timeout=8).close()
    line(OK, "Telegram MTProto (149.154.167.50:443)")
except Exception as e:
    line(BAD, f"Telegram MTProto: {type(e).__name__}", "Telegram серверларига тўғридан-тўғри уланиш керак")
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    s.sendto(b"\x00\x01\x00\x00\x21\x12\xa4\x42" + os.urandom(12), ("stun.l.google.com", 19302))
    s.recvfrom(256)
    line(OK, "UDP (овозли қўнғироқлар учун)")
except Exception as e:
    line(BAD, f"UDP ишламаяпти: {type(e).__name__}", "Овозли қўнғироқлар UDP орқали ўтади; фаервол UDP'ни очиши керак")

print("\n== 4. Созламалар (калитлар)")
cfg_path = Path(os.environ.get("MALIKA_DATA", "/opt/malika/data")) / "config.json"
if not cfg_path.exists():
    cfg_path = Path(__file__).resolve().parent / "data" / "config.json"
try:
    cfg = json.loads(cfg_path.read_text("utf-8"))
except Exception:
    cfg = None
if cfg is None:
    line(WARN, "Созламалар файли йўқ", "install.sh дан кейин ҳаволани очиб калитларни қўйинг")
else:
    for k, n in [("gapi_token", "Gapi токени"), ("anthropic_key", "Anthropic калити"), ("model", "Claude модели"),
                 ("api_id", "Telegram api_id"), ("api_hash", "Telegram api_hash"), ("tg_session", "Telegram'га кирилган")]:
        line(OK if cfg.get(k) else BAD, n, "" if cfg.get(k) else "Созлаш саҳифасида киритинг")

if systemd and shutil.which("systemctl"):
    st = subprocess.run(["systemctl", "is-active", "malika"], capture_output=True, text=True).stdout.strip()
    line(OK if st == "active" else WARN, f"malika хизмати: {st or 'йўқ'}",
         "" if st == "active" else "sudo bash install.sh")

print("\n" + ("Ҳаммаси жойида." if problems == 0 else f"Муаммолар: {problems} та. Юқоридаги ❌ қаторларни тузатинг."))
