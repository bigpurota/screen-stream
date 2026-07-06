#!/usr/bin/env python3
"""
tgstream — стрим экрана macOS прямо в Telegram-канал одной командой.

Получает RTMP-ключ через пользовательский API Telegram (Telethon),
сам создаёт/завершает трансляцию и управляет ffmpeg как фоновым демоном.

Команды:
  tg-stream login                  — один раз: ввод api_id/api_hash и вход в аккаунт
  tg-stream start <канал> [опции]  — создать трансляцию и пустить экран в эфир (фоном)
  tg-stream stop                   — остановить ffmpeg и завершить трансляцию
  tg-stream status                 — показать текущее состояние

Канал: @username, ссылка t.me/... или числовой id (ты должен быть админом).
"""
import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from telethon import TelegramClient, errors
from telethon.tl import functions, types

# ── пути конфигурации/состояния (секреты — вне проекта) ──────────────
# Публичные api_id/api_hash официального Telegram Desktop — позволяют войти
# без my.telegram.org. Это твой собственный аккаунт; меняется на свои в любой момент.
DEFAULT_API_ID = 2040
DEFAULT_API_HASH = "b18441a1ff607e10a989891a5462e627"

CONFIG_DIR = Path(os.path.expanduser("~/.config/tg-stream"))
CONFIG_FILE = CONFIG_DIR / "config.json"
SESSION = str(CONFIG_DIR / "session")
STATE_FILE = CONFIG_DIR / "state.json"
FFMPEG_LOG = CONFIG_DIR / "ffmpeg.log"

C_RED, C_GRN, C_CYN, C_YEL, C_DIM, C_0 = (
    "\033[31m", "\033[32m", "\033[36m", "\033[33m", "\033[2m", "\033[0m")


def die(msg):
    print(f"{C_RED}✗ {msg}{C_0}", file=sys.stderr)
    sys.exit(1)


def ok(msg):
    print(f"{C_GRN}✓ {msg}{C_0}")


def info(msg):
    print(f"{C_CYN}▸ {msg}{C_0}")


# ── конфиг (api_id / api_hash) ──────────────────────────────────────
def load_config():
    if not CONFIG_FILE.exists():
        return None
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return None


def save_config(cfg):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    os.chmod(CONFIG_FILE, 0o600)


def read_state():
    if not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return None


def write_state(state):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def clear_state():
    STATE_FILE.unlink(missing_ok=True)


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ── параметры захвата экрана (env, как в stream.sh) ─────────────────
def env(name, default):
    return os.environ.get(name, default)


def ffmpeg_args(rtmp_url):
    screen = env("SCREEN_INDEX", "3")
    audio = env("AUDIO_INDEX", "none")        # индекс микрофона или "none"
    fps = env("FPS", "30")
    scale = env("SCALE", "1280")              # ширина в px; "native"/"0" — без масштаба
    vbit = env("VBITRATE", "2500k")
    abit = env("ABITRATE", "128k")
    bufsize = env("BUFSIZE", "5000k")
    preset = env("PRESET", "veryfast")
    cursor = env("CURSOR", "1")

    if scale in ("", "0", "native"):
        vf = f"fps={fps},format=yuv420p"
    else:
        vf = f"fps={fps},scale={scale}:-2,format=yuv420p"

    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-f", "avfoundation", "-capture_cursor", cursor, "-framerate", fps]
    if audio == "none":
        # Telegram/RTMP без аудиодорожки не показывают поток → тихий звук.
        args += ["-i", f"{screen}:none",
                 "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        amap = ["-map", "0:v", "-map", "1:a"]
    else:
        args += ["-i", f"{screen}:{audio}"]
        amap = ["-map", "0:v", "-map", "0:a"]
    args += amap + [
        "-filter:v", vf,
        "-c:v", "libx264", "-preset", preset, "-tune", "zerolatency",
        "-g", fps, "-keyint_min", fps, "-sc_threshold", "0",
        "-b:v", vbit, "-maxrate", vbit, "-bufsize", bufsize,
        "-c:a", "aac", "-b:a", abit, "-ar", "44100", "-ac", "2",
        "-f", "flv", rtmp_url,
    ]
    return args


# ── Telethon helpers ────────────────────────────────────────────────
def make_client():
    cfg = load_config()
    if not cfg:
        die("Нет api_id/api_hash. Сначала: ./tg-stream login")
    return TelegramClient(SESSION, cfg["api_id"], cfg["api_hash"])


def extract_call(updates):
    """Достаёт InputGroupCall из ответа CreateGroupCall."""
    for u in getattr(updates, "updates", []):
        if isinstance(u, types.UpdateGroupCall):
            c = u.call
            return types.InputGroupCall(id=c.id, access_hash=c.access_hash)
    return None


async def get_existing_call(client, entity):
    """Текущая трансляция канала, если уже создана."""
    full = await client(functions.channels.GetFullChannelRequest(entity))
    return getattr(full.full_chat, "call", None)


# ── команды ─────────────────────────────────────────────────────────
async def cmd_login(args):
    cfg = load_config() or {}
    if not cfg.get("api_id") or not cfg.get("api_hash"):
        print("Нужны api_id/api_hash. Если my.telegram.org не открывается —")
        print("просто нажми Enter, используются встроенные публичные (Telegram Desktop).\n")
        raw = input("api_id (Enter — встроенные публичные): ").strip()
        if raw == "":
            cfg = {"api_id": DEFAULT_API_ID, "api_hash": DEFAULT_API_HASH}
            info("Использую встроенные публичные api_id/api_hash.")
        else:
            try:
                api_id = int(raw)
            except ValueError:
                die("api_id должен быть числом")
            api_hash = input("api_hash: ").strip()
            if not api_hash:
                die("api_hash пустой")
            cfg = {"api_id": api_id, "api_hash": api_hash}
        save_config(cfg)
        ok("Настройки сохранены")

    client = TelegramClient(SESSION, cfg["api_id"], cfg["api_hash"])
    info("Вход в Telegram (код придёт в приложении)…")
    await client.start()                       # интерактивно: телефон → код → 2FA
    me = await client.get_me()
    await client.disconnect()
    ok(f"Готово, вошёл как {me.first_name} (@{me.username or me.id}). "
       "Сессия сохранена — больше логиниться не нужно.")


async def cmd_start(args):
    if not Path(SESSION + ".session").exists():
        die("Нет сессии. Сначала: ./tg-stream login")

    st = read_state()
    if st and pid_alive(st.get("pid", -1)):
        die(f"Стрим уже запущен (pid {st['pid']}, канал {st.get('channel')}). "
            "Сначала ./tg-stream stop")

    client = make_client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        die("Сессия недействительна. Перелогинься: ./tg-stream login")

    try:
        entity = await client.get_entity(args.channel)
    except Exception as e:
        await client.disconnect()
        die(f"Не нашёл канал «{args.channel}»: {e}")

    info(f"Создаю трансляцию в «{getattr(entity, 'title', args.channel)}»…")
    call = None
    try:
        rnd = int.from_bytes(os.urandom(4), "little", signed=True)
        res = await client(functions.phone.CreateGroupCallRequest(
            peer=entity, random_id=rnd, rtmp_stream=True))
        call = extract_call(res)
    except errors.RPCError as e:
        # возможно, трансляция уже идёт — попробуем взять текущую
        info(f"CreateGroupCall: {e}. Беру уже существующую трансляцию…")
        try:
            call = await get_existing_call(client, entity)
        except Exception as e2:
            await client.disconnect()
            die(f"Не удалось создать/получить трансляцию: {e2}")
    if call is None:
        await client.disconnect()
        die("Telegram не вернул объект трансляции (call). "
            "Проверь, что ты админ канала и трансляции в нём разрешены.")

    info("Запрашиваю RTMP-ключ…")
    try:
        rtmp = await client(functions.phone.GetGroupCallStreamRtmpUrlRequest(
            peer=entity, revoke=False))
    except errors.RPCError as e:
        await client.disconnect()
        die(f"Не удалось получить RTMP-ключ: {e}")
    full_url = rtmp.url + rtmp.key
    await client.disconnect()

    # запуск ffmpeg как отдельного фонового процесса (демон)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(FFMPEG_LOG, "w")
    proc = subprocess.Popen(
        ffmpeg_args(full_url),
        stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True)

    write_state({
        "pid": proc.pid,
        "channel": args.channel,
        "title": getattr(entity, "title", args.channel),
        "call_id": call.id,
        "call_hash": call.access_hash,
        "server": rtmp.url,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    })

    # короткая проверка, что ffmpeg не упал на старте
    time.sleep(3)
    if proc.poll() is not None:
        tail = FFMPEG_LOG.read_text().splitlines()[-8:]
        clear_state()
        die("ffmpeg сразу завершился. Хвост лога:\n  " + "\n  ".join(tail))

    ok(f"Эфир пошёл → {st_title(args)} (pid {proc.pid})")
    print(f"{C_DIM}  Лог ffmpeg: {FFMPEG_LOG}{C_0}")
    print(f"{C_DIM}  Остановить: ./tg-stream stop{C_0}")


def st_title(args):
    return args.channel


async def cmd_manual(args):
    """Демон на вручную скопированном RTMP-ключе — без Telegram API и логина."""
    st = read_state()
    if st and pid_alive(st.get("pid", -1)):
        die(f"Стрим уже запущен (pid {st['pid']}). Сначала ./tg-stream stop")

    if args.key:
        url = args.server.rstrip("/") + "/" + args.key
    else:
        url = args.server                       # передали уже полный URL
    if not url.startswith(("rtmp://", "rtmps://")):
        die("Ожидаю RTMP-ссылку (rtmp:// или rtmps://)")

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(FFMPEG_LOG, "w")
    proc = subprocess.Popen(
        ffmpeg_args(url),
        stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True)
    write_state({
        "pid": proc.pid,
        "channel": "(ручной ключ)",
        "title": "(ручной ключ)",
        "server": url.rsplit("/", 1)[0] + "/",
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    time.sleep(3)
    if proc.poll() is not None:
        tail = FFMPEG_LOG.read_text().splitlines()[-8:]
        clear_state()
        die("ffmpeg сразу завершился. Хвост лога:\n  " + "\n  ".join(tail))
    ok(f"Эфир пошёл (pid {proc.pid})")
    print(f"{C_DIM}  Лог: {FFMPEG_LOG}   Остановить: ./tg-stream stop{C_0}")


async def cmd_stop(args):
    st = read_state()
    if not st:
        info("Активного стрима нет (нет state).")
        # всё равно попробуем завершить «висящую» трансляцию ниже не можем — нет call
        return

    pid = st.get("pid", -1)
    if pid_alive(pid):
        info(f"Останавливаю ffmpeg (pid {pid})…")
        try:
            os.killpg(os.getpgid(pid), signal.SIGINT)
        except Exception:
            try:
                os.kill(pid, signal.SIGINT)
            except Exception:
                pass
        for _ in range(10):
            if not pid_alive(pid):
                break
            time.sleep(0.3)
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
        ok("ffmpeg остановлен")
    else:
        info("ffmpeg уже не работал")

    # завершаем саму трансляцию в Telegram
    if st.get("call_id") and st.get("call_hash"):
        client = make_client()
        await client.connect()
        if await client.is_user_authorized():
            try:
                await client(functions.phone.DiscardGroupCallRequest(
                    call=types.InputGroupCall(id=st["call_id"], access_hash=st["call_hash"])))
                ok("Трансляция в Telegram завершена")
            except errors.RPCError as e:
                info(f"Трансляцию завершить не вышло ({e}) — возможно, уже закрыта")
        await client.disconnect()

    clear_state()
    ok("Готово")


async def cmd_status(args):
    st = read_state()
    if not st:
        print("Стрим не запущен.")
        return
    alive = pid_alive(st.get("pid", -1))
    dot = f"{C_GRN}● в эфире{C_0}" if alive else f"{C_RED}● процесс упал{C_0}"
    print(f"{dot}")
    print(f"  канал:   {st.get('title')} ({st.get('channel')})")
    print(f"  сервер:  {st.get('server')}")
    print(f"  pid:     {st.get('pid')}  (жив: {'да' if alive else 'нет'})")
    print(f"  старт:   {st.get('started')}")
    if not alive:
        print(f"{C_YEL}  ffmpeg не работает — запусти ./tg-stream stop, затем start заново{C_0}")
    if FFMPEG_LOG.exists():
        tail = FFMPEG_LOG.read_text().strip().splitlines()[-1:]
        if tail:
            print(f"{C_DIM}  лог: {tail[0][:100]}{C_0}")


def main():
    p = argparse.ArgumentParser(prog="tg-stream", description="Стрим экрана в Telegram одной командой")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="ввести api_id/api_hash и войти в аккаунт (один раз)")
    sp = sub.add_parser("start", help="создать трансляцию и пустить экран в эфир")
    sp.add_argument("channel", help="@username, ссылка t.me/... или id канала (ты — админ)")
    spm = sub.add_parser("manual", help="демон на ручном RTMP-ключе (без логина)")
    spm.add_argument("server", help="Server URL из Telegram, напр. rtmps://dc4-1.rtmp.t.me/s/")
    spm.add_argument("key", nargs="?", default=None, help="Stream Key (или передай полный URL одним аргументом)")
    sub.add_parser("stop", help="остановить ffmpeg и завершить трансляцию")
    sub.add_parser("status", help="показать состояние")
    args = p.parse_args()

    fn = {"login": cmd_login, "start": cmd_start, "manual": cmd_manual,
          "stop": cmd_stop, "status": cmd_status}[args.cmd]
    try:
        asyncio.run(fn(args))
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
