#!/usr/bin/env python3
"""
PSG Store Stock Monitor
Surveille le restock d'un article et envoie des notifications (ntfy.sh + email).

Usage:
  python monitor.py            # surveillance en boucle
  python monitor.py --test     # une seule vérification, affiche le résultat et quitte
  python monitor.py --debug    # dump texte visible de la page pour inspecter la structure
"""

import argparse
import asyncio
import json
import logging
import os
import random
import re
import smtplib
import sys
import time
import warnings
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import nodriver as uc
import requests
from bs4 import BeautifulSoup

# Suppress asyncio cleanup warnings on Windows (subprocess pipe close race)
warnings.filterwarnings("ignore", category=ResourceWarning)
# NOTE: do NOT set WindowsSelectorEventLoopPolicy — it breaks subprocess_exec,
# which nodriver needs to launch Chrome. ProactorEventLoop (Python 3.8+ default) is required.

# Fix UTF-8 output on Windows consoles (cp1252 by default)
if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Suppress "Exception ignored in __del__" pipe-close noise from ProactorEventLoop on Windows
_orig_unraisablehook = sys.unraisablehook
def _suppress_pipe_cleanup(exc_info):
    if isinstance(exc_info.exc_value, ValueError) and "I/O operation on closed pipe" in str(exc_info.exc_value):
        return
    _orig_unraisablehook(exc_info)
sys.unraisablehook = _suppress_pipe_cleanup

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config.json")

OUT_OF_STOCK_PHRASES = [
    "en rupture de stock",
    "rupture de stock",
    "out of stock",
    "épuisé",
    "indisponible",
]


# ---------------------------------------------------------------------------
# Config & Logging
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        sys.exit(f"[ERREUR] Fichier config introuvable : {CONFIG_FILE}")
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return json.load(f)


def setup_logging(log_file: str | None) -> None:
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers)
    # Réduire le bruit des logs internes nodriver/websockets
    for noisy in ("nodriver", "uc", "websockets", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Stock check via nodriver (Chrome CDP, sans détection WebDriver)
# ---------------------------------------------------------------------------

async def _fetch_page_html(url: str) -> tuple[str, str | None]:
    """
    Ouvre la page avec un Chrome headless non détectable.
    Retourne (html, error).
    """
    browser = None
    try:
        # --headless=new : nouveau mode headless Chrome (depuis v112), quasi indétectable
        # headless=False évite que nodriver ajoute l'ancien flag --headless
        browser = await uc.start(headless=False, browser_args=["--headless=new"])
        page = await browser.get(url)
        # Laisser le JS s'exécuter (chargement des données produit)
        await asyncio.sleep(random.uniform(4, 6))
        html = await page.get_content()
        return html, None
    except Exception as exc:
        # Use repr() so empty-message exceptions (e.g. NotImplementedError) stay truthy
        return "", repr(exc)
    finally:
        if browser:
            try:
                browser.stop()
            except Exception:
                pass


# Regex pour labels de taille vestimentaire valides
_SIZE_RE = re.compile(r"^(XS|S|M|L|XL|XXL|2XL|3XL|4XL|5XL|\d{2,3}(cm)?)$", re.IGNORECASE)


def _parse_available_sizes(soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    """
    Retourne (tailles_dispo, tailles_oos).
    Utilise data-trk-id^='size-selector-' (PSG store Aspire).
    Classe 'available' = dispo, 'unavailable'/'is-disabled' = OOS.
    """
    buttons = soup.select("[data-trk-id^='size-selector-']")

    if not buttons:
        # Fallback pour d'autres layouts
        for sel in (".size-selector button", "[data-size]", "[class*='size-selector'] button"):
            found = soup.select(sel)
            if found:
                buttons = found
                break

    available, oos = [], []
    for btn in buttons:
        label = btn.get_text(strip=True)
        if not label or not _SIZE_RE.match(label):
            continue
        classes = " ".join(btn.get("class", []))
        is_oos = (
            "unavailable" in classes
            or "is-disabled" in classes
            or btn.has_attr("disabled")
            or btn.get("aria-disabled") == "true"
        )
        if is_oos:
            oos.append(label)
        else:
            available.append(label)

    return available, oos


def check_stock_sync(url: str, target_sizes: list[str]) -> dict:
    html, error = asyncio.run(_fetch_page_html(url))

    if error:
        return {"in_stock": False, "available_sizes": [], "error": error, "page_text": "", "html_length": 0}

    soup = BeautifulSoup(html, "lxml")
    text_lower = soup.get_text(" ", strip=True).lower()

    available_sizes, oos_sizes = _parse_available_sizes(soup)
    all_size_buttons_found = bool(available_sizes or oos_sizes)

    if all_size_buttons_found:
        # On se fie uniquement aux classes des boutons (source la plus fiable)
        in_stock = len(available_sizes) > 0
    else:
        # Fallback si le sélecteur ne trouve rien : texte + bouton "ajouter au panier"
        has_oos_text = any(p in text_lower for p in OUT_OF_STOCK_PHRASES)
        add_btn = next(
            (b for b in soup.find_all("button")
             if b.get_text(strip=True).lower() in ("ajouter au panier", "add to cart")),
            None,
        )
        btn_active = add_btn and not (
            add_btn.has_attr("disabled")
            or add_btn.get("aria-disabled") == "true"
            or "disabled" in " ".join(add_btn.get("class", []))
        )
        in_stock = bool(btn_active) and not has_oos_text

    # --- Filtre tailles cibles ---
    if target_sizes and available_sizes:
        matches = [s for s in available_sizes if any(t.upper() in s.upper() for t in target_sizes)]
        if not matches:
            in_stock = False
            available_sizes = []
        else:
            available_sizes = matches

    return {
        "in_stock": in_stock,
        "available_sizes": available_sizes,
        "oos_sizes": oos_sizes,
        "error": None,
        "page_text": text_lower[:3000],
        "html_length": len(html),
    }


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def send_ntfy(cfg: dict, product_url: str, sizes: list[str], product_name: str = "Maillot PSG") -> None:
    if not cfg.get("enabled"):
        return
    sizes_str = ", ".join(sizes) if sizes else "verifier le site"
    try:
        resp = requests.post(
            f"{cfg['server']}/{cfg['topic']}",
            data=f"{product_name} en stock ! Tailles dispo : {sizes_str}",
            headers={
                "Title": f"RESTOCK PSG ! {product_name}",
                "Priority": "urgent",
                "Tags": "soccer,fire,shopping",
                "Click": product_url,
            },
            timeout=10,
        )
        resp.raise_for_status()
        logging.info(f"Notification ntfy envoyee -> topic '{cfg['topic']}'")
    except Exception as exc:
        logging.error(f"ntfy echec : {exc}")


def send_email(cfg: dict, product_url: str, sizes: list[str], product_name: str = "Maillot PSG") -> None:
    if not cfg.get("enabled"):
        return
    sizes_str = ", ".join(sizes) if sizes else "verifier le site"
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"RESTOCK PSG - {product_name} !"
        msg["From"] = cfg["sender"]
        msg["To"] = cfg["recipient"]
        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:500px">
          <h2 style="color:#003399">{product_name} de retour en stock !</h2>
          <p><b>Tailles disponibles :</b> {sizes_str}</p>
          <a href="{product_url}"
             style="background:#003399;color:white;padding:12px 24px;
                    text-decoration:none;border-radius:4px;display:inline-block;margin:12px 0">
            Acheter maintenant
          </a>
          <p style="color:#888;font-size:12px">
            Detecte le {datetime.now().strftime('%d/%m/%Y a %H:%M:%S')}
          </p>
        </div>
        """
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP(cfg["smtp_server"], cfg["smtp_port"]) as server:
            server.ehlo()
            server.starttls()
            server.login(cfg["sender"], cfg["password"])
            server.sendmail(cfg["sender"], cfg["recipient"], msg.as_string())
        logging.info(f"Email envoye a {cfg['recipient']}")
    except Exception as exc:
        logging.error(f"Email echec : {exc}")


def notify_all(config: dict, product_url: str, sizes: list[str], product_name: str = "Maillot PSG") -> None:
    send_ntfy(config["ntfy"], product_url, sizes, product_name)
    send_email(config["email"], product_url, sizes, product_name)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def _get_products(config: dict) -> list[dict]:
    """Retourne la liste des produits depuis config. Supporte l'ancien format product_url."""
    if "products" in config:
        return config["products"]
    return [{"name": "Maillot PSG", "url": config["product_url"]}]


def run_monitor(config: dict) -> None:
    products = _get_products(config)
    interval_min = config.get("check_interval_minutes", 3)
    target_sizes = config.get("target_sizes", [])

    logging.info("=" * 60)
    logging.info("PSG Stock Monitor demarre (nodriver / Chrome CDP)")
    for p in products:
        logging.info(f"  Produit : {p['name']}")
        logging.info(f"  URL     : {p['url']}")
    logging.info(f"Intervalle : ~{interval_min} min (+-30s de jitter)")
    logging.info(f"Tailles    : {target_sizes if target_sizes else 'toutes'}")
    logging.info("=" * 60)

    last_states: dict[str, bool | None] = {p["url"]: None for p in products}
    consecutive_errors = 0
    check_count = 0

    while True:
        check_count += 1
        had_error = False

        for product in products:
            url = product["url"]
            name = product["name"]
            result = check_stock_sync(url, target_sizes)

            if result["error"]:
                consecutive_errors += 1
                logging.warning(f"[#{check_count}] {name} - Erreur ({consecutive_errors}/5): {result['error']}")
                had_error = True
                continue

            in_stock = result["in_stock"]
            sizes = result["available_sizes"]
            last_state = last_states[url]

            oos = result.get("oos_sizes", [])
            status_label = "EN STOCK" if in_stock else "rupture de stock"
            sizes_label = f"dispo:[{', '.join(sizes)}]" if sizes else ""
            oos_label = f"oos:[{', '.join(oos)}]" if oos else ""
            logging.info(f"[#{check_count}] {name} : {status_label} {sizes_label} {oos_label}".strip())

            if in_stock and last_state is False:
                logging.info(f">>> RESTOCK DETECTE : {name} ! Envoi des notifications...")
                notify_all(config, url, sizes, name)
            elif in_stock and last_state is None:
                logging.info(f">>> Deja en stock au demarrage : {name} ! Envoi notifications...")
                notify_all(config, url, sizes, name)

            last_states[url] = in_stock

        if had_error:
            if consecutive_errors >= 5:
                logging.error("5 erreurs consecutives -> pause 15 min")
                consecutive_errors = 0
                time.sleep(900)
            else:
                time.sleep(60)
            continue

        consecutive_errors = 0
        jitter = random.uniform(-30, 30)
        sleep_s = interval_min * 60 + jitter
        logging.info(f"    Prochaine verification dans {sleep_s:.0f}s")
        time.sleep(sleep_s)


def run_test(config: dict) -> None:
    products = _get_products(config)
    target_sizes = config.get("target_sizes", [])

    for product in products:
        url = product["url"]
        name = product["name"]
        print(f"\n--- {name} ---")
        print(f"URL : {url}\n")
        result = check_stock_sync(url, target_sizes)

        if result["error"]:
            print(f"ERREUR : {result['error']}")
            continue

        print(f"En stock      : {result['in_stock']}")
        print(f"Tailles dispo : {result['available_sizes'] or 'aucune detectee'}")
        if not result["in_stock"]:
            print("[Info] Rupture de stock - notif envoyee au retour en stock.")


def run_debug(config: dict) -> None:
    products = _get_products(config)

    for product in products:
        url = product["url"]
        name = product["name"]
        print(f"\nDump : {name}\n{url}\n{'='*60}")
        result = check_stock_sync(url, [])

        if result["error"]:
            print(f"ERREUR : {result['error']}")
            continue

        print(f"[HTML recu]       {result['html_length']} caracteres")
        if result["html_length"] == 0:
            print("[ATTENTION] Page vide - site bloque probablement le bot")
            continue

        print(result["page_text"])
        print(f"\n{'='*60}")
        print(f"[Dispo]    {result['available_sizes']}")
        print(f"[OOS]      {result.get('oos_sizes', [])}")
        print(f"[In stock] {result['in_stock']}")


def run_notify_test(config: dict) -> None:
    """Envoie une notification de test pour chaque produit configure."""
    products = _get_products(config)
    print("\nTest de notification...")
    for product in products:
        send_ntfy(config["ntfy"], product["url"], ["M", "L", "XL"], product["name"])
        send_email(config["email"], product["url"], ["M", "L", "XL"], product["name"])
    print("Termine. Verifie ton appli ntfy / boite mail.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PSG Store Stock Monitor")
    parser.add_argument("--test", action="store_true", help="Vérification unique puis quitte")
    parser.add_argument("--debug", action="store_true", help="Dump texte brut de la page")
    parser.add_argument("--notify-test", action="store_true", help="Envoie une notif de test sans vérifier le stock")
    args = parser.parse_args()

    cfg = load_config()

    if args.debug:
        setup_logging(None)
        run_debug(cfg)
    elif args.notify_test:
        setup_logging(None)
        run_notify_test(cfg)
    elif args.test:
        setup_logging(None)
        run_test(cfg)
    else:
        setup_logging(cfg.get("log_file", "monitor.log"))
        try:
            run_monitor(cfg)
        except KeyboardInterrupt:
            logging.info("Arret par l'utilisateur (Ctrl+C).")
