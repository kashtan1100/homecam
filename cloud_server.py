# -*- coding: utf-8 -*-
"""
ОБЛАЧНЫЙ СЕРВЕР «Домашний пульт».

Живёт в интернете (Render/Fly/любой хостинг с Python). Телефон сам
подключается к нему и переотправляет свои команды, а вы заходите на
публичный адрес в браузере — видите и управляете телефонами БЕЗ
домашнего компьютера.

Схема:  телефон ──(long-poll)──► ЭТОТ СЕРВЕР ◄──(браузер)── вы

Запуск локально для проверки:   python cloud_server.py
На хостинге порт берётся из переменной окружения PORT.

Настройки через переменные окружения (на хостинге задаются в панели):
  VIEW_PASSWORD  — пароль для входа в браузере (по умолчанию "demo1234")
  PHONE_SECRET   — секрет, которым телефон подтверждает себя (по умолчанию "phone-secret")
"""
import json
import os
import queue
import secrets
import threading
import time
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "8000"))
VIEW_PASSWORD = os.environ.get("VIEW_PASSWORD", "demo1234")
PHONE_SECRET = os.environ.get("PHONE_SECRET", "phone-secret")
HERE = os.path.dirname(os.path.abspath(__file__))

# Подключённые телефоны: id -> {"name", "last_seen"}
phones = {}
# Очередь запросов к каждому телефону: id -> Queue(item)
phone_queues = {}
# Ожидание ответов: reqId -> item
pending = {}
state_lock = threading.Lock()
SESSIONS = set()

ONLINE_WINDOW = 35  # секунд: телефон считается онлайн, если выходил на связь недавно


def phone_queue(pid):
    with state_lock:
        if pid not in phone_queues:
            phone_queues[pid] = queue.Queue()
        return phone_queues[pid]


def new_session():
    t = secrets.token_hex(24)
    SESSIONS.add(t)
    return t


# --------------------------------------------------------------- Страница входа

LOGIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Вход</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#111;color:#eee;font-family:system-ui,sans-serif}.box{background:#1a1a1a;padding:32px;
border-radius:14px;width:320px;max-width:90vw;text-align:center}h1{font-size:22px;margin:0 0 6px}
p{color:#aaa;font-size:14px;margin:0 0 18px}input{width:100%;box-sizing:border-box;font-size:16px;
padding:12px;border-radius:9px;border:1px solid #444;background:#111;color:#eee;margin-bottom:12px}
button{width:100%;font-size:16px;padding:12px;border:0;border-radius:9px;background:#1d6b2c;color:#fff;
cursor:pointer}.err{color:#e06060;font-size:14px;margin-bottom:10px;min-height:18px}</style></head>
<body><form class="box" method="POST" action="/login"><h1>🏠 Домашний пульт</h1>
<p>Введите пароль для доступа.</p><div class="err">%ERR%</div>
<input type="password" name="password" placeholder="Пароль" autofocus>
<button type="submit">Войти</button></form></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json; charset=utf-8", code=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        if extra:
            for k, v in extra:
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    # ---- вход (браузер) ----
    def token(self):
        try:
            c = http_cookies.SimpleCookie(self.headers.get("Cookie", ""))
            if "hc_cloud" in c:
                return c["hc_cloud"].value
        except Exception:
            pass
        return None

    def authed(self):
        t = self.token()
        return bool(t) and t in SESSIONS

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/login":
            length = int(self.headers.get("Content-Length", 0) or 0)
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace") if length else "")
            if form.get("password", [""])[0] == VIEW_PASSWORD:
                t = new_session()
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie",
                                 f"hc_cloud={t}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                time.sleep(1)
                self._send(LOGIN_PAGE.replace("%ERR%", "Неверный пароль"), "text/html; charset=utf-8")
            return
        # ---- ответ от телефона ----
        if path == "/phone/reply":
            self.phone_reply()
            return
        self._send('{"error":"not found"}', code=404)

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        q = parse_qs(url.query)

        # ===== Сторона ТЕЛЕФОНА (секрет вместо пароля) =====
        if path == "/phone/next":
            self.phone_next(q)
            return

        # ===== Сторона БРАУЗЕРА =====
        if path == "/logout":
            t = self.token()
            if t:
                SESSIONS.discard(t)
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", "hc_cloud=; Path=/; Max-Age=0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if not self.authed():
            if path == "/" or path.startswith("/?"):
                self._send(LOGIN_PAGE.replace("%ERR%", ""), "text/html; charset=utf-8")
            else:
                self._send('{"error":"auth"}', code=401)
            return

        if path == "/":
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self._send(f.read(), "text/html; charset=utf-8")
            except Exception:
                self._send("index.html не найден", "text/plain; charset=utf-8", 500)
            return

        if path == "/devices":
            now = time.time()
            with state_lock:
                lst = [{"id": pid, "name": info["name"]}
                       for pid, info in phones.items() if now - info["last_seen"] < ONLINE_WINDOW]
            self._send(json.dumps({"phones": lst}, ensure_ascii=False))
            return

        if path.startswith("/dev/"):
            self.relay_to_phone(path, url.query)
            return

        self._send('{"error":"not found"}', code=404)

    # --------------------------------------------- Браузер -> телефон
    def relay_to_phone(self, path, query):
        # /dev/<id>/<хвост пути>
        rest = path[len("/dev/"):]
        slash = rest.find("/")
        if slash < 0:
            return self._send('{"error":"bad path"}', code=400)
        pid = rest[:slash]
        tail = rest[slash:]  # например /photo или /sms/list

        now = time.time()
        with state_lock:
            online = pid in phones and now - phones[pid]["last_seen"] < ONLINE_WINDOW
        if not online:
            return self._send('{"error":"offline"}', code=503)

        if tail.endswith("/stream"):
            # живое видео через облако не гоняем — браузер берёт снимки
            return self._send('{"error":"use_snapshot"}', code=501)

        req_id = secrets.token_hex(8)
        item = {"reqId": req_id, "path": tail, "query": query,
                "event": threading.Event(), "status": None,
                "ctype": None, "body": None}
        with state_lock:
            pending[req_id] = item
        phone_queue(pid).put(item)

        if item["event"].wait(timeout=30):
            self._send(item["body"] or b"", item["ctype"] or "application/octet-stream",
                       item["status"] or 200)
        else:
            with state_lock:
                pending.pop(req_id, None)
            self._send('{"error":"timeout"}', code=504)

    # --------------------------------------------- Телефон забирает запрос
    def phone_next(self, q):
        if q.get("secret", [""])[0] != PHONE_SECRET:
            return self._send('{"error":"bad_secret"}', code=403)
        pid = q.get("id", [""])[0].strip()
        name = q.get("name", ["Телефон"])[0].strip() or "Телефон"
        if not pid:
            return self._send('{"error":"no_id"}', code=400)
        with state_lock:
            phones[pid] = {"name": name, "last_seen": time.time()}
        try:
            item = phone_queue(pid).get(timeout=25)
        except queue.Empty:
            return self._send('{"empty":true}')  # ничего нет — телефон опросит снова
        self._send(json.dumps({"reqId": item["reqId"], "path": item["path"],
                               "query": item["query"]}, ensure_ascii=False))

    # --------------------------------------------- Телефон отдаёт ответ
    def phone_reply(self):
        q = parse_qs(urlparse(self.path).query)
        if q.get("secret", [""])[0] != PHONE_SECRET:
            return self._send('{"error":"bad_secret"}', code=403)
        req_id = q.get("reqId", [""])[0]
        status = int(q.get("status", ["200"])[0])
        ctype = self.headers.get("X-Content-Type", "application/octet-stream")
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b""
        with state_lock:
            item = pending.pop(req_id, None)
        if item:
            item["status"] = status
            item["ctype"] = ctype
            item["body"] = body
            item["event"].set()
        self._send('{"ok":true}')


def main():
    print(f"Облачный сервер запущен на порту {PORT}")
    print(f"  Пароль входа (VIEW_PASSWORD): {VIEW_PASSWORD}")
    print(f"  Секрет телефона (PHONE_SECRET): {PHONE_SECRET}")
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
