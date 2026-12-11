"""Monitor de passagens para a lua de mel em Curaçao.

Uma viagem só, com datas fixas (config.json, bloco "trip"): São Paulo → Curaçao na ida
e Curaçao → São Paulo na volta.

Fontes:
  - sites de promoção (RSS), procurando posts sobre Curaçao;
  - Aviasales (API de dados da Travelpayouts): preço para as datas exatas;
  - Google Flights (via SerpApi): confere ao vivo o preço das mesmas datas.
Avisa no Telegram. Segredos por variáveis de ambiente:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TRAVELPAYOUTS_TOKEN e SERPAPI_KEY.

Uso:
  python monitor.py             roda uma vez e envia os avisos
  python monitor.py --dry-run   roda uma vez e só imprime os avisos na tela
  python monitor.py --chat-id   mostra o ID dos chats que falaram com o bot
"""

import calendar
import html
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
TRIP = CONFIG["trip"]
DEPART = date.fromisoformat(TRIP["depart"])
RETURN = date.fromisoformat(TRIP["return"])
STATE_FILE = Path(os.environ.get("STATE_FILE", ROOT / "state.json"))
DRY_RUN = "--dry-run" in sys.argv
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TRAVELPAYOUTS_TOKEN = os.environ.get("TRAVELPAYOUTS_TOKEN", "")
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
SENT = 0  # mensagens enviadas nesta execução
WARNINGS = []  # falhas parciais (uma consulta ou um feed); a execução segue
FAILURES = []  # fontes que falharam por inteiro; a execução termina com erro no fim
TP_STATS = {"calls": 0, "failed": 0}
OUTBOX = []  # mensagens desta execução; saem todas no fim


# ---------- Erros ----------

def log(level, message):
    """No GitHub Actions vira anotação (aviso ou erro) na página da execução."""
    print(f"::{level}::{message}" if os.environ.get("GITHUB_ACTIONS") else f"{level.upper()}: {message}", file=sys.stderr)


def warn(message):
    """Registra uma falha parcial; a execução segue."""
    WARNINGS.append(message)
    log("warning", message)


def fail(message):
    """Registra uma falha de fonte inteira; a execução termina com erro no fim."""
    FAILURES.append(message)
    log("error", message)


def run_source(name, func, default=None):
    """Roda uma fonte isolada: se ela quebrar, as outras seguem e o erro aparece no fim."""
    try:
        return func()
    except Exception as exc:
        fail(f"{name}: {type(exc).__name__}: {exc}")
        return default


# ---------- Utilidades ----------

def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (monitor-lua-de-mel)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def load_state():
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    state.setdefault("seen_posts", [])
    state.setdefault("serpapi", {"month": "", "used": 0})
    state.setdefault("google", None)  # último preço conferido no Google Flights
    state.setdefault("lowest", None)  # menor preço já visto
    # Descarta o que era do monitor antigo (várias datas e Aruba).
    state["alerted"] = {k: v for k, v in state.get("alerted", {}).items() if k.startswith("cur|")}
    for old in ("google_best",):
        state.pop(old, None)
    return state


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def brasilia_now():
    return datetime.now(timezone.utc) - timedelta(hours=3)


def normalize(text):
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def brl(value):
    return f"R$ {value:,.0f}".replace(",", ".")


def link(url, label):
    return f'<a href="{html.escape(url)}">{label}</a>'


def per_person_limit():
    """As APIs dão o preço por pessoa; o teto do config é para o casal."""
    return TRIP["max_price_couple_brl"] / TRIP["travelers"]


def price_line(price):
    return f"<b>{brl(price * TRIP['travelers'])} o casal</b> ({brl(price)} por pessoa)"


def trip_label():
    return (f"SP → Curaçao {DEPART:%d/%m/%Y} · Curaçao → SP {RETURN:%d/%m/%Y} "
            f"({(RETURN - DEPART).days} dias)")


def send(text, silent=False):
    global SENT
    SENT += 1
    OUTBOX.append((text, silent))


def flush():
    for text, silent in OUTBOX:
        try:
            deliver(text, silent)
        except Exception as exc:
            fail(f"Telegram: {type(exc).__name__}: {exc}")
    OUTBOX.clear()


def deliver(text, silent=False):
    if DRY_RUN or not TELEGRAM_TOKEN:
        print(text, "\n" + "-" * 40)
        return
    # De madrugada a mensagem chega sem som.
    quiet = silent or CONFIG["quiet_hours"]["start"] <= brasilia_now().hour < CONFIG["quiet_hours"]["end"]
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
        "disable_notification": "true" if quiet else "false",
    }).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data, timeout=30)


# ---------- Sites de promoção ----------

def check_feeds(state):
    seen = state["seen_posts"]
    patterns = [re.compile(r"\b" + re.escape(normalize(k)) + r"\b") for k in CONFIG["keywords"]]
    failed = 0
    for feed in CONFIG["feeds"]:
        try:
            root = ET.fromstring(http_get(feed))
        except Exception as exc:
            failed += 1
            warn(f"Feed {feed}: {exc}")
            continue
        for item in root.iter("item"):
            title = item.findtext("title") or ""
            url = item.findtext("link") or ""
            guid = item.findtext("guid") or url
            if guid in seen:
                continue
            text = normalize(title + " " + (item.findtext("description") or ""))
            if any(p.search(text) for p in patterns):
                send(f"🌴 <b>Promoção encontrada</b>\n{html.escape(title)}\n{html.escape(url)}")
                seen.append(guid)
    state["seen_posts"] = seen[-500:]
    if CONFIG["feeds"] and failed == len(CONFIG["feeds"]):
        raise RuntimeError("nenhum feed pôde ser lido")


# ---------- Aviasales (Travelpayouts) ----------

def tp_get(path, **params):
    params.update(token=TRAVELPAYOUTS_TOKEN, currency="brl", market=TRIP["market"])
    body = json.loads(http_get(f"https://api.travelpayouts.com{path}?" + urllib.parse.urlencode(params)))
    if not body.get("success"):
        raise RuntimeError(body.get("error"))
    return body["data"]


def tp_try(label, path, **params):
    """Consulta o Aviasales; em caso de falha registra o aviso e devolve None."""
    TP_STATS["calls"] += 1
    try:
        return tp_get(path, **params)
    except Exception as exc:
        TP_STATS["failed"] += 1
        warn(f"Aviasales {label}: {exc}")
        return None


def cheapest(tickets, depart, back=None):
    """O bilhete mais barato que bate exatamente com a data (e a de volta, se houver)."""
    valid = [t for t in tickets or []
             if t.get("price") and t["departure_at"][:10] == depart.isoformat()
             and (back is None or (t.get("return_at") or "")[:10] == back.isoformat())]
    return min(valid, key=lambda t: t["price"]) if valid else None


def check_aviasales():
    """Menor preço por pessoa nas datas exatas: ida e volta na mesma passagem ou dois trechos separados."""
    if not TRAVELPAYOUTS_TOKEN:
        print("TRAVELPAYOUTS_TOKEN não definido; pulando o Aviasales.")
        return None
    origin, dest = TRIP["origin"], TRIP["destination"]
    path = "/aviasales/v3/prices_for_dates"
    roundtrips = tp_try("ida e volta", path, origin=origin, destination=dest, departure_at=DEPART.isoformat(),
                        return_at=RETURN.isoformat(), one_way="false", sorting="price", limit=30)
    outbound = tp_try("ida", path, origin=origin, destination=dest, departure_at=DEPART.isoformat(),
                      one_way="true", sorting="price", limit=30)
    inbound = tp_try("volta", path, origin=dest, destination=origin, departure_at=RETURN.isoformat(),
                     one_way="true", sorting="price", limit=30)
    if TP_STATS["failed"] == TP_STATS["calls"]:
        raise RuntimeError("todas as consultas ao Aviasales falharam")
    options = []
    both = cheapest(roundtrips, DEPART, RETURN)
    if both:
        options.append({"price": both["price"], "legs": [both]})
    out, ret = cheapest(outbound, DEPART), cheapest(inbound, RETURN)
    if out and ret:
        options.append({"price": out["price"] + ret["price"], "legs": [out, ret]})
    if not options:
        print("Aviasales: sem preço para essas datas.")
        return None
    best = min(options, key=lambda o: o["price"])
    print(f"Aviasales: {brl(best['price'])}/pessoa")
    return best


def aviasales_links(best):
    legs = [leg for leg in best["legs"] if leg.get("link")]
    if len(legs) == 1:
        return link("https://www.aviasales.com" + legs[0]["link"], "Ver no Aviasales")
    if len(legs) == 2:
        return (link("https://www.aviasales.com" + legs[0]["link"], "Ida (Aviasales)") + " · "
                + link("https://www.aviasales.com" + legs[1]["link"], "Volta (Aviasales)"))
    return ""


def alert_aviasales(state, best):
    legs = best["legs"]
    if len(legs) == 1:
        detail = "ida e volta na mesma passagem"
        stops = f"{legs[0].get('transfers', '?')} ida / {legs[0].get('return_transfers', '?')} volta"
    else:
        detail = f"ida {brl(legs[0]['price'])} + volta {brl(legs[1]['price'])}"
        stops = f"{legs[0].get('transfers', '?')} ida / {legs[1].get('transfers', '?')} volta"
    airlines = ", ".join(sorted({leg.get("airline", "?") for leg in legs}))
    send(
        f"✈️ <b>Abaixo de {brl(TRIP['max_price_couple_brl'])} o casal!</b> (Aviasales)\n"
        f"{trip_label()}\n{price_line(best['price'])}\n"
        f"Por pessoa: {detail}\n"
        f"Cias: {airlines} · conexões: {stops}\n{aviasales_links(best)}\n"
        "<i>Preço visto nas últimas 48h; confira antes de comprar.</i>"
    )


# ---------- Google Flights (SerpApi) ----------

def serpapi_allowed(state):
    """Distribui a cota mensal da SerpApi ao longo do mês."""
    budget = state["serpapi"]
    today = date.today()
    if budget["month"] != today.strftime("%Y-%m"):
        budget.update(month=today.strftime("%Y-%m"), used=0)
    allowed = TRIP["serpapi_monthly_budget"] * today.day / calendar.monthrange(today.year, today.month)[1]
    return budget["used"] < allowed


def search_google_flights():
    params = {
        "engine": "google_flights",
        "type": 1,  # ida e volta
        "departure_id": TRIP["google_origins"],
        "arrival_id": TRIP["destination"],
        "outbound_date": DEPART.isoformat(),
        "return_date": RETURN.isoformat(),
        "adults": 1,
        "currency": "BRL",
        "hl": "pt-BR",
        "gl": "br",
        "api_key": SERPAPI_KEY,
    }
    result = json.loads(http_get("https://serpapi.com/search.json?" + urllib.parse.urlencode(params)))
    options = [o for o in result.get("best_flights", []) + result.get("other_flights", []) if o.get("price")]
    return (min(options, key=lambda o: o["price"]) if options else None), result


def check_google_flights(state):
    """A cada execução (dentro da cota), confere ao vivo o preço das datas da viagem."""
    if not SERPAPI_KEY:
        return
    if not serpapi_allowed(state):
        print("Cota da SerpApi deste período já usada; Google Flights fica para a próxima.")
        return
    state["serpapi"]["used"] += 1
    try:
        found, result = search_google_flights()
    except Exception as exc:
        warn(f"Google Flights: {exc}")
        return
    if not found:
        print("Google Flights sem resultados.")
        return
    price = found["price"]
    url = result.get("search_metadata", {}).get("google_flights_url", "")
    print(f"Google Flights: {brl(price)}/pessoa")
    state["google"] = {"price": price, "checked": date.today().isoformat(), "url": url}
    key = "cur|google"
    if price <= per_person_limit() and price < state["alerted"].get(key, float("inf")) * 0.97:
        airlines = sorted({seg["airline"] for seg in found.get("flights", []) if seg.get("airline")})
        send(
            f"✅ <b>Confirmado no Google Flights: abaixo de {brl(TRIP['max_price_couple_brl'])} o casal!</b>\n"
            f"{trip_label()}\n{price_line(price)}, ida e volta\n"
            f"Cias (ida): {', '.join(airlines) or '?'}\n{link(url, 'Abrir no Google Flights') if url else ''}"
        )
        state["alerted"][key] = price


# ---------- Melhor preço, resumo semanal e execução vazia ----------

def current_options(state, aviasales):
    """Preços atuais por fonte: o do Aviasales desta execução e o do Google Flights de até 7 dias."""
    options = []
    if aviasales:
        options.append({"source": "Aviasales", "price": aviasales["price"], "links": aviasales_links(aviasales)})
    google = state.get("google")
    if google and date.fromisoformat(google["checked"]) >= date.today() - timedelta(days=7):
        options.append({"source": "Google Flights", "price": google["price"],
                        "links": link(google["url"], "Ver no Google Flights") if google["url"] else ""})
    return options


def update_lowest(state, options):
    """Guarda o menor preço já visto e avisa quando ele cai pelo menos 3% (mesmo acima do teto)."""
    if not options:
        return
    best = min(options, key=lambda o: o["price"])
    lowest = state["lowest"]
    if lowest and best["price"] >= lowest["price"] * 0.97:
        return
    state["lowest"] = {"price": best["price"], "source": best["source"], "date": date.today().isoformat()}
    if lowest and best["price"] > per_person_limit():
        send(f"📉 <b>Novo menor preço</b> ({best['source']})\n{trip_label()}\n{price_line(best['price'])}"
             + (f"\n{best['links']}" if best["links"] else "")
             + f"\n<i>Antes: {brl(lowest['price'] * TRIP['travelers'])} o casal.</i>", silent=True)


def best_text(options):
    lines = []
    for option in sorted(options, key=lambda o: o["price"]):
        lines.append(f"• {option['source']}: {price_line(option['price'])}"
                     + (f" · {option['links']}" if option["links"] else ""))
    return "\n".join(lines)


WEEKDAYS = ["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo"]


def weekly_summary(state, options):
    """Uma vez por semana, manda os preços atuais e o menor já visto, mesmo acima do teto."""
    cfg = CONFIG["weekly_summary"]
    now = brasilia_now()
    week = now.strftime("%G-W%V")
    due = now.weekday() == WEEKDAYS.index(normalize(cfg["weekday"])) and now.hour >= cfg["hour"]
    if not due or state.get("last_summary") == week:
        return
    text = (f"📊 <b>Resumo semanal</b>\n{trip_label()}\n"
            f"Teto: {brl(TRIP['max_price_couple_brl'])} o casal · faltam {(DEPART - date.today()).days} dias\n\n")
    text += best_text(options) if options else "Sem preço conferido nesta semana."
    lowest = state.get("lowest")
    if lowest:
        text += (f"\n\n🏆 Menor já visto: {brl(lowest['price'] * TRIP['travelers'])} o casal "
                 f"({lowest['source']}, {date.fromisoformat(lowest['date']):%d/%m})")
    send(text)
    state["last_summary"] = week


def report_empty_run(state, options):
    """Avisa, sem som, que a execução rodou e não achou nada novo."""
    text = f"🔎 Rodei às {brasilia_now():%Hh%M} e não encontrei promoção nova."
    if options:
        text += f"\n\n<b>{trip_label()}</b>\n{best_text(options)}"
    else:
        text += "\n\nSem preço conferido para as datas da viagem."
    send(text, silent=True)


# ---------- Telegram ----------

def show_chat_ids():
    updates = json.loads(http_get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"))
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("title") or u["message"]["chat"].get("first_name")
             for u in updates.get("result", []) if "message" in u}
    if not chats:
        print("Nenhuma mensagem encontrada. Mande uma mensagem no grupo (ou para o bot) e tente de novo.")
    for chat_id, name in chats.items():
        print(f"{chat_id}  ({name})")


def main():
    if "--chat-id" in sys.argv:
        show_chat_ids()
        return
    state = load_state()
    # Cada fonte roda isolada: se uma quebrar, as outras seguem. O estado é salvo mesmo
    # assim, para um erro não repetir avisos já enviados nem gastar de novo a cota da SerpApi.
    try:
        if DEPART < date.today():
            print("A data de ida já passou; nada a monitorar além dos sites de promoção.")
        run_source("sites de promoção", lambda: check_feeds(state))
        aviasales = None
        if DEPART >= date.today():
            aviasales = run_source("Aviasales", check_aviasales)
            if aviasales and aviasales["price"] <= per_person_limit():
                if aviasales["price"] < state["alerted"].get("cur|aviasales", float("inf")) * 0.97:
                    alert_aviasales(state, aviasales)
                    state["alerted"]["cur|aviasales"] = aviasales["price"]
            run_source("Google Flights", lambda: check_google_flights(state))
        options = current_options(state, aviasales)
        run_source("menor preço", lambda: update_lowest(state, options))
        run_source("resumo semanal", lambda: weekly_summary(state, options))
        if SENT == 0 and CONFIG.get("report_empty_runs", True) and not FAILURES:
            run_source("aviso de execução vazia", lambda: report_empty_run(state, options))
    finally:
        try:
            flush()
        finally:
            save_state(state)
    if FAILURES:
        print(f"{len(FAILURES)} fonte(s) com falha:\n- " + "\n- ".join(FAILURES), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
