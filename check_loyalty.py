#!/usr/bin/env python3
"""
Ada Mall Loyalty monitor.

Jednom dnevno cita javni API loyalty programa Ada Mall-a, poredi sa jucerasnjim
stanjem (state.json) i salje email ako se kod proizvoda od MIN_POINTS+ bodova:
  - pojavio NOVI proizvod, ili
  - desila DOPUNA zaliha (rasprodat proizvod ponovo ima slobodnih komada,
    ili je ukupna kolicina povecana).

Ako nema promena, mail se ne salje.

Potrebne env promenljive (GitHub Secrets):
  GMAIL_USER          - tvoja Gmail adresa (sa nje se salje)
  GMAIL_APP_PASSWORD  - Gmail "App password" (16 znakova)
  MAIL_TO             - (opciono) primalac; podrazumevano isto sto i GMAIL_USER
Opciono:
  MIN_POINTS          - prag bodova (podrazumevano 1000, ukljucivo)
"""

import html
import json
import os
import smtplib
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

API_URL = "https://adamall.com/loyalty/api/v2/public/business/details/1/active-program"
PAGE_URL = "https://adamall.com/loyalty/"
MEDIA_BASE = "https://adamall.com/loyalty-media/"
STATE_FILE = Path(__file__).with_name("state.json")
MIN_POINTS = int(os.environ.get("MIN_POINTS", "1000"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "sr-RS,sr;q=0.9,en;q=0.8",
    "Referer": PAGE_URL,
}


# ---------------------------------------------------------------- fetch/parse
def fetch_program() -> dict:
    req = urllib.request.Request(API_URL, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def thumb_url(reward: dict) -> str | None:
    img = (reward.get("reward") or {}).get("image") or {}
    for t in img.get("thumbnails") or []:
        if t.get("size") == 270 and t.get("pathIsValid"):
            return MEDIA_BASE + urllib.parse.quote(t["resourcePath"])
    if img.get("resourcePath"):
        return MEDIA_BASE + urllib.parse.quote(img["resourcePath"])
    return None


def parse_products(program: dict) -> dict:
    """Vraca {id: {...}} za sve aktivne proizvode (bez filtera po bodovima)."""
    rewards = program.get("rewards")
    if not isinstance(rewards, list):
        raise ValueError("API odgovor nema listu 'rewards' - format se mozda promenio.")
    out = {}
    for r in rewards:
        if not r.get("enabled", True):
            continue
        pts = (r.get("points_amount") or {}).get("points")
        if pts is None:
            pts = r.get("points") or 0
        out[str(r["id"])] = {
            "name": (r.get("name") or "").strip(),
            "points": int(pts),
            "quantity": int(r.get("quantity") or 0),
            "free": int(r.get("quantityFree") or 0),
            "active_to": (r.get("activeTo") or "")[:10],
            "image": thumb_url(r),
        }
    return out


# ---------------------------------------------------------------- diff
def diff(old: dict, new: dict) -> tuple[list, list]:
    new_items, restocked = [], []
    for pid, p in new.items():
        if p["points"] < MIN_POINTS:
            continue
        prev = old.get(pid)
        if prev is None:
            new_items.append(p)
        elif p["free"] > 0 and (prev["free"] == 0 or p["quantity"] > prev["quantity"]):
            restocked.append({**p, "prev_free": prev["free"]})
    key = lambda x: (-x["points"], x["name"])
    return sorted(new_items, key=key), sorted(restocked, key=key)


# ---------------------------------------------------------------- email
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


def fmt_pts(n: int) -> str:
    return f"{n:,}".replace(",", ".")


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
        f"<p>Promene na Ada Mall loyalty stranici u odnosu na juče "
        f"(proizvodi od {fmt_pts(MIN_POINTS)} i više bodova):</p>"
        + _section("🆕 Novi proizvodi", [_row(p) for p in new_items])
        + _section(
            "🔄 Dopunjene zalihe",
            [_row(p, f' <span style="color:#666">(juče: {p["prev_free"]})</span>') for p in restocked],
        )
        + f'<p style="margin-top:20px"><a href="{PAGE_URL}">Otvori loyalty stranicu →</a></p>'
        "</div>"
    )
    return subject, body


def build_baseline_report(products: dict) -> tuple[str, str]:
    big = sorted(
        (p for p in products.values() if p["points"] >= MIN_POINTS),
        key=lambda x: (-x["points"], x["name"]),
    )
    subject = "Ada Mall loyalty: praćenje pokrenuto"
    body = (
        '<div style="font-family:Arial,sans-serif;max-width:620px">'
        "<p>Praćenje je uspešno pokrenuto. Od sutra stiže mail samo kada se pojavi "
        f"novi proizvod ili dopuna zaliha za proizvode od {fmt_pts(MIN_POINTS)}+ bodova.</p>"
        f"<p>Trenutno stanje ({len(big)} proizvoda od {fmt_pts(MIN_POINTS)}+ bodova):</p>"
        + f'<table style="border-collapse:collapse">{"".join(_row(p) for p in big)}</table>'
        + f'<p style="margin-top:20px"><a href="{PAGE_URL}">Otvori loyalty stranicu →</a></p>'
        "</div>"
    )
    return subject, body


def send_mail(subject: str, html_body: str) -> None:
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("MAIL_TO") or user
    if not user or not pwd:
        print("!! GMAIL_USER / GMAIL_APP_PASSWORD nisu podešeni - mail nije poslat.")
        print(subject)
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


# ---------------------------------------------------------------- main
def main() -> int:
    try:
        products = parse_products(fetch_program())
    except Exception as e:  # mreža, blokada, promena formata
        print(f"!! Greška pri čitanju API-ja: {e!r}")
        send_mail(
            "Ada Mall loyalty: provera nije uspela",
            f"<p>Današnja provera nije uspela:</p><pre>{html.escape(repr(e))}</pre>"
            "<p>Stanje od juče je sačuvano; sutra se pokušava ponovo.</p>",
        )
        return 1

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not STATE_FILE.exists():
        send_mail(*build_baseline_report(products))
    else:
        old = json.loads(STATE_FILE.read_text("utf-8")).get("products", {})
        new_items, restocked = diff(old, products)
        print(f"Proizvoda ukupno: {len(products)} | novi: {len(new_items)} | dopune: {len(restocked)}")
        if new_items or restocked:
            send_mail(*build_report(new_items, restocked))
        else:
            print("Nema promena - mail se ne šalje.")

    STATE_FILE.write_text(
        json.dumps({"checked_at": now, "products": products}, ensure_ascii=False, indent=1, sort_keys=True),
        "utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
