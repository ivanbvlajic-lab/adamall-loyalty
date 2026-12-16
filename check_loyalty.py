#!/usr/bin/env python3
"""
Ada Mall Loyalty monitor.

Na svakih ~5 min cita javni API loyalty programa Ada Mall-a, poredi sa prethodnim
stanjem (state.json) i javlja ako se kod proizvoda od MIN_POINTS+ bodova:
  - pojavio NOVI proizvod, ili
  - povecao broj slobodnih komada (dopuna zaliha ili otkazana rezervacija).

Obavestenja:
  - push na telefon (ntfy) - samo kad ima bar jedan proizvod koji JE dostupan
  - mail - za svaku promenu (i za nove proizvode koji su vec rasprodati)

Ako sajt privremeno ne odgovori (npr. 403), tiho se pokusava na sledecoj proveri;
obavestenje o gresci stize tek posle FAIL_ALERT_AFTER uzastopnih neuspeha.

Env promenljive (GitHub Secrets):
  GMAIL_USER          - Gmail adresa sa koje se salje
  GMAIL_APP_PASSWORD  - Gmail "App password" (16 znakova)
  MAIL_TO             - (opciono) primalac; podrazumevano GMAIL_USER
  NTFY_TOPIC          - (opciono) ime ntfy teme za push na telefon
  MIN_POINTS          - (opciono) prag bodova, podrazumevano 1000 (ukljucivo)
"""

import html
import json
import os
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

API_URL = "https://adamall.com/loyalty/api/v2/public/business/details/1/active-program"
PAGE_URL = "https://adamall.com/loyalty/"
MEDIA_BASE = "https://adamall.com/loyalty-media/"
NTFY_URL = "https://ntfy.sh/"
STATE_FILE = Path(__file__).with_name("state.json")
MIN_POINTS = int(os.environ.get("MIN_POINTS", "1000"))
FAIL_ALERT_AFTER = int(os.environ.get("FAIL_ALERT_AFTER", "24"))  # uzastopnih neuspeha -> jedno upozorenje (24 x 5 min = ~2 sata)
HEARTBEAT_HOUR = int(os.environ.get("HEARTBEAT_HOUR", "9"))  # jutarnji push "monitor radi" (beogradsko vreme)
FETCH_ATTEMPTS = 1            # pokusaja u okviru jedne provere
FETCH_RETRY_WAIT = 15         # sekundi izmedju pokusaja

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "sr-RS,sr;q=0.9,en;q=0.8",
    "Referer": PAGE_URL,
}


# ---------------------------------------------------------------- fetch/parse
def fetch_program() -> dict:
    last_err = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(API_URL, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            print(f"Pokušaj {attempt}/{FETCH_ATTEMPTS} nije uspeo: {e!r}")
            if attempt < FETCH_ATTEMPTS:
                time.sleep(FETCH_RETRY_WAIT)
    raise last_err


def thumb_url(reward: dict) -> str | None:
    img = (reward.get("reward") or {}).get("image") or {}
    for t in img.get("thumbnails") or []:
        if t.get("size") == 270 and t.get("pathIsValid"):
            return MEDIA_BASE + urllib.parse.quote(t["resourcePath"])
    if img.get("resourcePath"):
        return MEDIA_BASE + urllib.parse.quote(img["resourcePath"])
    return None


def parse_products(program: dict) -> dict:
    """Vraca {id: {...}} za aktivne proizvode od MIN_POINTS+ bodova."""
    rewards = program.get("rewards")
    if not isinstance(rewards, list):
        raise ValueError("API odgovor nema listu 'rewards' - format se možda promenio.")
    out = {}
    for r in rewards:
        if not r.get("enabled", True):
            continue
        pts = (r.get("points_amount") or {}).get("points")
        if pts is None:
            pts = r.get("points") or 0
        if int(pts) < MIN_POINTS:
            continue
        out[str(r["id"])] = {
            "name": (r.get("name") or "").strip(),
            "points": int(pts),
            "quantity": int(r.get("quantity") or 0),
            "free": int(r.get("quantityFree") or 0),
            "active_to": (r.get("activeTo") or "")[:10],
            "active_from": (r.get("activeFrom") or "")[:10],
            "image": thumb_url(r),
        }
    return out


# ---------------------------------------------------------------- diff
RECENT_FROM = (datetime.now(ZoneInfo("Europe/Belgrade")).date().fromordinal(
    datetime.now(ZoneInfo("Europe/Belgrade")).date().toordinal() - 3)).isoformat()


def diff(old: dict, new: dict) -> tuple[list, list]:
    new_items, restocked = [], []
    for pid, p in new.items():
        if p["points"] < MIN_POINTS:
            continue
        prev = old.get(pid)
        if prev is None:
            # Proizvod koji ne znamo: javi kao NOV samo ako je stvarno skoro dodat
            # (npr. posle promene praga ne prijavljuj stare proizvode kao nove).
            if (p.get("active_from") or "9999") >= RECENT_FROM:  # bez datuma -> tretiraj kao nov
                new_items.append(p)
        elif p["free"] > 0 and prev.get("free", 0) == 0:  # bio rasprodat, sad ima
            restocked.append({**p, "prev_free": prev.get("free", 0)})
    key = lambda x: (-x["points"], x["name"])
    return sorted(new_items, key=key), sorted(restocked, key=key)


# ---------------------------------------------------------------- formatting
def fmt_pts(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _row(p: dict, extra: str = "") -> str:
    img = (
        f'<img src="{html.escape(p["image"])}" width="90" style="border-radius:6px">'
        if p.get("image") else ""
    )
    stock = (
        f'<b style="color:#1a7f37">{p["free"]} slobodno</b> od {p["quantity"]}'
        if p["free"] > 0 else '<span style="color:#b42318">rasprodato</span>'
    )
    return (
        "<tr>"
        f'<td style="padding:8px;vertical-align:top">{img}</td>'
        f'<td style="padding:8px;vertical-align:top">'
        f'<div style="font-weight:600">{html.escape(p["name"])}</div>'
        f'<div style="font-size:18px;margin:4px 0">{fmt_pts(p["points"])} bodova</div>'
        f"<div>{stock}{extra}</div>"
        f'<div style="color:#666;font-size:12px">Važi do {p["active_to"]}</div>'
        "</td></tr>"
    )


def _section(title: str, rows: list[str]) -> str:
    if not rows:
        return ""
    return (
        f'<h3 style="margin:20px 0 6px">{title}</h3>'
        f'<table style="border-collapse:collapse">{"".join(rows)}</table>'
    )


def build_report(new_items, restocked) -> tuple[str, str]:
    parts = []
    if new_items:
        parts.append(f"novi proizvodi: {len(new_items)}")
    if restocked:
        parts.append(f"dopune: {len(restocked)}")
    subject = f"Ada Mall loyalty: {', '.join(parts)} ({fmt_pts(MIN_POINTS)}+ bodova)"
    body = (
        '<div style="font-family:Arial,sans-serif;max-width:620px">'
        f"<p>Promene na Ada Mall loyalty stranici od prethodne provere "
        f"(proizvodi od {fmt_pts(MIN_POINTS)} i više bodova):</p>"
        + _section("🆕 Novi proizvodi", [_row(p) for p in new_items])
        + _section(
            "🔄 Vraćeni / dopunjeni",
            [_row(p, f' <span style="color:#666">(pre: {p["prev_free"]})</span>') for p in restocked],
        )
        + f'<p style="margin-top:20px"><a href="{PAGE_URL}">Otvori loyalty stranicu →</a></p>'
        "</div>"
    )
    return subject, body


def build_push(new_items, restocked) -> dict | None:
    """Push samo za proizvode koji su trenutno dostupni."""
    avail = [("🆕", p) for p in new_items if p["free"] > 0] + \
            [("🔄", p) for p in restocked if p["free"] > 0]
    if not avail:
        return None
    lines = [f'{tag} {p["name"]} — {fmt_pts(p["points"])} b. — {p["free"]} kom.' for tag, p in avail]
    title = ("Ada Mall: " + avail[0][1]["name"])[:120] if len(avail) == 1 \
        else f"Ada Mall: {len(avail)} proizvoda dostupno"
    msg = {
        "title": title,
        "message": "\n".join(lines),
        "priority": 5,
        "tags": ["shopping_cart"],
        "click": PAGE_URL,
    }
    if avail[0][1].get("image"):
        msg["attach"] = avail[0][1]["image"]
    return msg


# ---------------------------------------------------------------- send
def send_mail(subject: str, html_body: str) -> None:
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("MAIL_TO") or user
    if not user or not pwd:
        print(f"!! Gmail nije podešen - mail nije poslat: {subject}")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Ada Mall monitor <{user}>"
    msg["To"] = to
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pwd.replace(" ", ""))
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())
    print(f"Mail poslat na {to}: {subject}")


def send_push(msg: dict) -> None:
    """Salje hitno obavestenje na sve podesene kanale (Telegram i/ili ntfy)."""
    send_telegram(msg)
    send_ntfy(msg)


def send_telegram(msg: dict) -> None:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        print(f"-- Telegram nije podešen - preskačem: {msg['title']}")
        return
    text = f"<b>{html.escape(msg['title'])}</b>\n{html.escape(msg.get('message', ''))}"
    if msg.get("click"):
        text += f'\n\n<a href="{html.escape(msg["click"])}">Otvori loyalty stranicu →</a>'
    data = urllib.parse.urlencode({
        "chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
        "disable_web_page_preview": "true",
        "disable_notification": "false" if msg.get("priority", 3) >= 3 else "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"Telegram poslat ({resp.status}): {msg['title']}")
    except Exception as e:  # obavestenje ne sme da obori proveru
        print(f"!! Telegram nije uspeo: {e!r}")


def send_ntfy(msg: dict) -> None:
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic:
        return
    data = json.dumps({"topic": topic, **msg}).encode("utf-8")
    req = urllib.request.Request(NTFY_URL, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"ntfy poslat ({resp.status}): {msg['title']}")
    except Exception as e:
        print(f"!! ntfy nije uspeo: {e!r}")


# ---------------------------------------------------------------- state
def load_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    return json.loads(STATE_FILE.read_text("utf-8"))


def save_state(products: dict, fail_count: int, hb_date: str = "") -> None:
    STATE_FILE.write_text(
        json.dumps({"fail_count": fail_count, "hb_date": hb_date, "products": products},
                   ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        "utf-8",
    )


# ---------------------------------------------------------------- heartbeat
def heartbeat(hb_date: str, products: dict) -> str:
    """Jednom dnevno, od HEARTBEAT_HOUR h, push da monitor radi. Vraca novi hb_date."""
    now = datetime.now(ZoneInfo("Europe/Belgrade"))
    today = now.strftime("%Y-%m-%d")
    if hb_date == today or now.hour < HEARTBEAT_HOUR:
        return hb_date
    avail = sorted((p for p in products.values() if p["free"] > 0), key=lambda x: -x["points"])
    lines = [f'{p["name"]} — {fmt_pts(p["points"])} b. — {p["free"]} kom.' for p in avail]
    body = (f"Poslednja provera {now:%H:%M} – OK.\n"
            + ("Dostupno (1000+):\n" + "\n".join(lines) if lines
               else "Od 1000+ bodova trenutno ništa nije dostupno."))
    send_push({"title": "Ada Mall monitor radi ✅", "message": body[:1000],
               "priority": 3, "tags": ["white_check_mark"], "click": PAGE_URL})
    return today


# ---------------------------------------------------------------- main
def main() -> int:
    state = load_state()
    old_products = (state or {}).get("products", {})
    fail_count = int((state or {}).get("fail_count", 0))
    hb_date = (state or {}).get("hb_date", "")

    try:
        products = parse_products(fetch_program())
    except Exception as e:
        fail_count += 1
        print(f"!! Provera nije uspela ({fail_count}. put zaredom): {e!r}")
        if fail_count == FAIL_ALERT_AFTER:
            send_mail(
                "Ada Mall loyalty: provere ne uspevaju",
                f"<p>Poslednjih {FAIL_ALERT_AFTER} provera zaredom nije uspelo. Poslednja greška:</p>"
                f"<pre>{html.escape(repr(e))}</pre>"
                "<p>Monitor nastavlja da pokušava. "
                "Novi mail o grešci stiže tek ako provere ponovo prorade pa opet stanu.</p>",
            )
            send_push({"title": "Ada Mall monitor: provere ne uspevaju",
                       "message": f"{FAIL_ALERT_AFTER} neuspeha zaredom: {e!r}"[:300],
                       "priority": 3, "tags": ["warning"]})
        if state is not None:
            save_state(old_products, fail_count, hb_date)  # jutarnji push ceka prvu uspesnu proveru
        return 0  # privremena greska - ne obara workflow (nema GitHub "failed" mailova)

    if state is None:
        print(f"Prvo pokretanje - zapamćeno {len(products)} proizvoda, obaveštenja od sledeće provere.")
    else:
        new_items, restocked = diff(old_products, products)
        print(f"Proizvoda {fmt_pts(MIN_POINTS)}+: {len(products)} | novi: {len(new_items)} | vraćeni: {len(restocked)}")
        if new_items or restocked:
            push = build_push(new_items, restocked)
            if push:
                send_push(push)
            send_mail(*build_report(new_items, restocked))
        else:
            print("Nema promena.")

    hb_date = heartbeat(hb_date, products)
    save_state(products, 0, hb_date)
    return 0


if __name__ == "__main__":
    if "--test-push" in sys.argv:
        send_push({"title": "Test: Ada Mall monitor 🔔",
                   "message": "Ako ovo vidiš kao obaveštenje na telefonu, sve radi.",
                   "priority": 5, "click": PAGE_URL})
        sys.exit(0)
    sys.exit(main())
