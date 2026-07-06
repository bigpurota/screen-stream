#!/usr/bin/env python3
"""
webcast — трансляция экрана через WebRTC с минимальной задержкой (<1с).

Картинку захватывает браузер (getDisplayMedia), видео идёт напрямую
браузер↔браузер (P2P через STUN). Этот сервер только сводит участников
(обмен SDP/ICE) и отдаёт страницы — сам поток через себя НЕ гонит.

Запуск:
    ./webcast              # https на :8443, печатает ссылки
Открой на этом Маке https://localhost:8443 → «Поделиться экраном».
Зрителю дай https://<твой-LAN-IP>:8443/view (один раз подтвердит сертификат).

Остановить: Ctrl+C
"""
import asyncio
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path

from aiohttp import web, WSMsgType

PORT = int(os.environ.get("PORT", "8443"))
HERE = Path(__file__).resolve().parent
CERT_DIR = HERE / ".webcast"
CERT = CERT_DIR / "cert.pem"
KEY = CERT_DIR / "key.pem"

C_GRN, C_CYN, C_YEL, C_DIM, C_0 = "\033[32m", "\033[36m", "\033[33m", "\033[2m", "\033[0m"


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))          # маршрут не шлёт пакетов, только выбирает интерфейс
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def ensure_cert(ip):
    if CERT.exists() and KEY.exists():
        try:
            txt = subprocess.run(["openssl", "x509", "-in", str(CERT), "-noout", "-text"],
                                 capture_output=True, text=True).stdout
            if ip in txt:
                return                       # текущий cert уже покрывает этот IP
        except Exception:
            return
    CERT_DIR.mkdir(exist_ok=True)
    print(f"{C_CYN}▸ Генерирую самоподписанный сертификат…{C_0}")
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048",
        "-keyout", str(KEY), "-out", str(CERT), "-days", "825", "-nodes",
        "-subj", "/CN=webcast",
        "-addext", f"subjectAltName=IP:{ip},IP:127.0.0.1,DNS:localhost",
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ── состояние сигналинга ────────────────────────────────────────────
broadcaster = None          # WebSocket вещателя (один)
viewers = {}                # id -> WebSocket зрителя
counter = 0


async def send(ws, obj):
    if ws is not None and not ws.closed:
        await ws.send_json(obj)


async def ws_handler(request):
    global broadcaster, counter
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    role = None
    vid = None

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            data = msg.json()
            t = data.get("type") or data.get("role")

            if data.get("role") == "broadcaster":
                role, broadcaster = "broadcaster", ws
                # сообщаем о уже подключённых зрителях
                for v in list(viewers):
                    await send(ws, {"type": "viewer-join", "id": v})

            elif data.get("role") == "viewer":
                role = "viewer"
                counter += 1
                vid = str(counter)
                viewers[vid] = ws
                await send(broadcaster, {"type": "viewer-join", "id": vid})

            elif role == "broadcaster" and t in ("offer", "ice"):
                # вещатель → конкретному зрителю
                to = data.get("to")
                payload = {k: data[k] for k in ("type", "sdp", "candidate") if k in data}
                await send(viewers.get(to), payload)

            elif role == "viewer" and t in ("answer", "ice"):
                # зритель → вещателю (помечаем своим id)
                payload = {"type": t, "from": vid}
                for k in ("sdp", "candidate"):
                    if k in data:
                        payload[k] = data[k]
                await send(broadcaster, payload)
    finally:
        if role == "broadcaster":
            broadcaster = None
        elif role == "viewer" and vid is not None:
            viewers.pop(vid, None)
            await send(broadcaster, {"type": "viewer-leave", "id": vid})
    return ws


async def page_broadcaster(request):
    return web.Response(text=BROADCASTER_HTML, content_type="text/html")


async def page_viewer(request):
    return web.Response(text=VIEWER_HTML, content_type="text/html")


# ── HTML/JS ─────────────────────────────────────────────────────────
COMMON_CSS = """
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html,body { height:100%; margin:0; }
  body { background:#0b0d10; color:#e7ebf0; font:14px/1.5 -apple-system,system-ui,sans-serif;
         display:flex; flex-direction:column; align-items:center; }
  header { width:100%; padding:10px 16px; display:flex; gap:10px; align-items:center;
           border-bottom:1px solid #1c2128; background:#0e1116; }
  .dot { width:9px; height:9px; border-radius:50%; background:#f44; box-shadow:0 0 8px #f44; }
  .dot.live { background:#3fb950; box-shadow:0 0 8px #3fb950; }
  h1 { font-size:14px; font-weight:600; margin:0; }
  #status { margin-left:auto; color:#8b949e; font-size:12px; }
  main { flex:1; width:100%; display:flex; align-items:center; justify-content:center; padding:12px; }
  video { width:100%; max-width:1280px; max-height:100%; background:#000; border-radius:10px; }
  button { font:600 15px system-ui; padding:12px 22px; border:0; border-radius:10px;
           background:#2f81f7; color:#fff; cursor:pointer; }
  button:hover { background:#4090ff; }
  .hint { color:#8b949e; font-size:12px; padding:0 16px 14px; text-align:center; }
"""

def build_ice():
    """ICE-серверы. Свой TURN — через env TURN_HOST/TURN_USER/TURN_PASS (coturn на VPS)."""
    servers = ["{urls:'stun:stun.l.google.com:19302'}"]
    host = os.environ.get("TURN_HOST")
    if host:
        u = os.environ.get("TURN_USER", "")
        p = os.environ.get("TURN_PASS", "")
        servers.append(f"{{urls:'turn:{host}:3478',username:'{u}',credential:'{p}'}}")
        servers.append(f"{{urls:'turn:{host}:3478?transport=tcp',username:'{u}',credential:'{p}'}}")
        servers.append(f"{{urls:'turns:{host}:5349?transport=tcp',username:'{u}',credential:'{p}'}}")
    else:
        # best-effort публичный TURN, если свой не задан
        for port in ("80", "443"):
            servers.append(f"{{urls:'turn:openrelay.metered.ca:{port}',"
                           "username:'openrelayproject',credential:'openrelayproject'}")
    return "[" + ",".join(servers) + "]"


ICE = build_ice()

BROADCASTER_HTML = """<!doctype html><html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Вещание экрана</title><style>__CSS__</style></head><body>
<header><span class="dot" id="dot"></span><h1>Вещание экрана</h1>
<span id="status">не запущено</span></header>
<main id="main">
  <div style="text-align:center">
    <button id="share">▶︎ Поделиться экраном</button>
    <p class="hint" id="link"></p>
  </div>
</main>
<video id="preview" autoplay playsinline muted style="display:none"></video>
<p class="hint">Зрители подключаются по ссылке выше. Видео идёт напрямую — задержка минимальная.</p>
<script>
const ICE = __ICE__;
const ws = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws');
const pcs = {};                       // id зрителя -> RTCPeerConnection
let stream = null;
const dot=document.getElementById('dot'), statusEl=document.getElementById('status');
const link=document.getElementById('link');

ws.onopen = () => { if (stream) ws.send(JSON.stringify({role:'broadcaster'})); };

document.getElementById('share').onclick = async () => {
  try {
    stream = await navigator.mediaDevices.getDisplayMedia({video:{frameRate:{ideal:30,max:60}}, audio:true});
  } catch(e){ statusEl.textContent='отменено'; return; }
  document.getElementById('main').innerHTML='';
  const v=document.getElementById('preview'); v.style.display='block';
  document.getElementById('main').appendChild(v); v.srcObject=stream;
  dot.classList.add('live'); statusEl.textContent='в эфире · зрителей: 0';
  const url = location.origin+'/view';
  // показываем ссылку для зрителей в шапке
  statusEl.title = url;
  if (ws.readyState===1) ws.send(JSON.stringify({role:'broadcaster'}));
  stream.getVideoTracks()[0].onended = ()=>{ statusEl.textContent='остановлено'; dot.classList.remove('live');
    Object.values(pcs).forEach(pc=>pc.close()); };
};

function count(){ statusEl.textContent='в эфире · зрителей: '+Object.keys(pcs).length; }

async function newViewer(id){
  if(!stream) return;
  const pc = new RTCPeerConnection({iceServers:ICE});
  pcs[id]=pc;
  stream.getTracks().forEach(t=>pc.addTrack(t,stream));
  pc.onicecandidate = e=>{ if(e.candidate) ws.send(JSON.stringify({type:'ice',to:id,candidate:e.candidate})); };
  pc.onconnectionstatechange = ()=>{ if(['failed','closed','disconnected'].includes(pc.connectionState)){
      pc.close(); delete pcs[id]; count(); } };
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  ws.send(JSON.stringify({type:'offer',to:id,sdp:pc.localDescription}));
  count();
}

ws.onmessage = async (ev)=>{
  const m = JSON.parse(ev.data);
  if(m.type==='viewer-join') newViewer(m.id);
  else if(m.type==='viewer-leave'){ if(pcs[m.id]){pcs[m.id].close(); delete pcs[m.id]; count();} }
  else if(m.type==='answer' && pcs[m.from]) await pcs[m.from].setRemoteDescription(m.sdp);
  else if(m.type==='ice' && pcs[m.from] && m.candidate){ try{await pcs[m.from].addIceCandidate(m.candidate);}catch(e){} }
};
</script></body></html>"""

VIEWER_HTML = """<!doctype html><html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Просмотр экрана</title><style>__CSS__</style></head><body>
<header><span class="dot" id="dot"></span><h1>Просмотр экрана</h1>
<span id="status">подключение…</span></header>
<main><video id="video" autoplay playsinline controls></video></main>
<p class="hint">Если чёрный экран — вещатель ещё не нажал «Поделиться экраном». Звук — кнопкой в плеере.</p>
<script>
const ICE = __ICE__;
const video=document.getElementById('video'), dot=document.getElementById('dot'), statusEl=document.getElementById('status');
const ws = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws');
let pc=null;
ws.onopen = ()=>{ ws.send(JSON.stringify({role:'viewer'})); statusEl.textContent='ждём вещателя…'; };
ws.onmessage = async (ev)=>{
  const m=JSON.parse(ev.data);
  if(m.type==='offer'){
    pc = new RTCPeerConnection({iceServers:ICE});
    pc.ontrack = e=>{ video.srcObject=e.streams[0]; dot.classList.add('live'); statusEl.textContent='в эфире'; };
    pc.onicecandidate = e=>{ if(e.candidate) ws.send(JSON.stringify({type:'ice',candidate:e.candidate})); };
    pc.onconnectionstatechange = ()=>{ statusEl.textContent=pc.connectionState; };
    await pc.setRemoteDescription(m.sdp);
    const ans = await pc.createAnswer();
    await pc.setLocalDescription(ans);
    ws.send(JSON.stringify({type:'answer',sdp:pc.localDescription}));
  } else if(m.type==='ice' && pc && m.candidate){ try{await pc.addIceCandidate(m.candidate);}catch(e){} }
};
ws.onclose = ()=>{ statusEl.textContent='соединение закрыто'; dot.classList.remove('live'); };
</script></body></html>"""

for _name in ("BROADCASTER_HTML", "VIEWER_HTML"):
    globals()[_name] = globals()[_name].replace("__CSS__", COMMON_CSS).replace("__ICE__", ICE)


def build_app():
    app = web.Application()
    app.add_routes([
        web.get("/", page_broadcaster),
        web.get("/view", page_viewer),
        web.get("/ws", ws_handler),
    ])
    return app


async def serve_tunnel(app):
    """Публичный доступ через cloudflared: работает с любого Wi-Fi/интернета."""
    if not shutil.which("cloudflared"):
        print("cloudflared не установлен: brew install cloudflared", file=sys.stderr)
        sys.exit(1)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()          # локальный origin, без TLS

    proc = subprocess.Popen(
        ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{PORT}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    public = {"url": None}
    rx = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

    def reader():
        for line in proc.stdout:
            m = rx.search(line)
            if m and not public["url"]:
                public["url"] = m.group(0)
        # дренируем поток, чтобы cloudflared не блокировался на записи в pipe

    threading.Thread(target=reader, daemon=True).start()
    print(f"\n{C_CYN}▸ Поднимаю туннель cloudflared…{C_0}")
    for _ in range(300):
        if public["url"]:
            break
        await asyncio.sleep(0.1)

    url = public["url"]
    if not url:
        print("Не удалось получить публичный URL от cloudflared.", file=sys.stderr)
    else:
        print(f"\n{C_GRN}✓ Публичная трансляция (работает с любого Wi-Fi):{C_0}")
        print(f"  Вести отсюда:  {C_YEL}{url}{C_0}")
        print(f"  Зрителю:       {C_YEL}{url}/view{C_0}")
        print(f"{C_DIM}  Сертификат валидный — предупреждений не будет.{C_0}")
        print(f"{C_DIM}  Остановить: Ctrl+C{C_0}\n")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        proc.terminate()


def main():
    tunnel = "--tunnel" in sys.argv[1:]
    app = build_app()

    if tunnel:
        try:
            asyncio.run(serve_tunnel(app))
        except KeyboardInterrupt:
            print()
        return

    if "--http" in sys.argv[1:]:             # за реверс-прокси (Caddy/nginx) на VPS — TLS снаружи
        print(f"\n{C_GRN}✓ WebRTC-сервер запущен (HTTP, за реверс-прокси).{C_0}")
        print(f"  Слушаю {C_YEL}http://0.0.0.0:{PORT}{C_0} — поставь спереди Caddy/nginx с HTTPS.")
        print(f"{C_DIM}  Остановить: Ctrl+C{C_0}\n")
        web.run_app(app, host="0.0.0.0", port=PORT, print=None)
        return

    ip = os.environ.get("IP") or lan_ip()    # IP=100.x.x.x ./webcast — для VPN-адреса (Tailscale и т.п.)
    try:
        ensure_cert(ip)
    except Exception as e:
        print(f"Не удалось создать сертификат: {e}", file=sys.stderr)
        sys.exit(1)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(CERT), str(KEY))

    print()
    print(f"{C_GRN}✓ WebRTC-сервер запущен (локальная сеть).{C_0}")
    print(f"  Веди отсюда (этот Mac):  {C_YEL}https://localhost:{PORT}{C_0}")
    print(f"  Ссылка зрителям:         {C_YEL}https://{ip}:{PORT}/view{C_0}")
    print(f"{C_DIM}  (зритель подтвердит самоподписанный сертификат: «Подробнее → Всё равно открыть»){C_0}")
    print(f"{C_DIM}  Зрителям с другого Wi-Fi: запусти с  --tunnel{C_0}")
    print(f"{C_DIM}  Остановить: Ctrl+C{C_0}\n")

    web.run_app(app, host="0.0.0.0", port=PORT, ssl_context=ctx, print=None)


if __name__ == "__main__":
    main()
