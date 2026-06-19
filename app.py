"""
HR Prospection App — Flask
Scrape LinkedIn -> Genere emails -> Envoie via Gmail bot

AJOUT : persistance disque des resultats. L'etat (entreprise, profils,
fichiers generes) est sauvegarde dans static/last_state.json a chaque
scraping reussi, et recharge automatiquement au demarrage de l'app.
Comme ca, si tu fermes/relances le serveur ou rouvres la page, les
profils precedemment scrapes sont toujours la et tu peux directement
tester l'envoi de mail sans re-scraper.
"""

from flask import Flask, render_template, request, jsonify, send_file
import threading, json, os, time
from pathlib import Path
from static.scraper import run_scraper
from static.gmail_bot import run_gmail_bot

app = Flask(__name__)

# ── Persistance disque ──────────────────────────────────────────────────────
STATE_FILE = Path(__file__).parent / "static" / "last_state.json"

def load_persisted_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "company"     : data.get("company", ""),
                    "profiles"    : data.get("profiles", []),
                    "emails_file" : data.get("emails_file"),
                    "report_file" : data.get("report_file"),
                }
        except Exception as e:
            print(f"Impossible de charger l'etat sauvegarde : {e}")
    return {"company": "", "profiles": [], "emails_file": None, "report_file": None}

def save_persisted_state():
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "company"     : state.get("company", ""),
                "profiles"    : state["profiles"],
                "emails_file" : state["emails_file"],
                "report_file" : state["report_file"],
            }, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Impossible de sauvegarder l'etat : {e}")

# ── État global partagé (rechargé depuis le disque au démarrage) ───────────
_persisted = load_persisted_state()
state = {
    "scraping"    : False,
    "sending"     : False,
    "logs"        : [],
    "company"     : _persisted["company"],
    "profiles"    : _persisted["profiles"],
    "emails_file" : _persisted["emails_file"],
    "report_file" : _persisted["report_file"],
}

def log(msg):
    ts = time.strftime("%H:%M:%S")
    state["logs"].append(f"[{ts}] {msg}")
    if len(state["logs"]) > 500:
        state["logs"] = state["logs"][-500:]
    print(msg)

# ── Routes principales ──────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/start-scrape", methods=["POST"])
def start_scrape():
    if state["scraping"]:
        return jsonify({"error": "Scraping déjà en cours"}), 400

    data    = request.json
    company = data.get("company", "").strip()
    city    = data.get("city", "").strip()
    country = data.get("country", "France").strip()

    if not company:
        return jsonify({"error": "Nom d'entreprise requis"}), 400

    state["scraping"]    = True
    state["logs"]        = []
    state["company"]     = company
    state["profiles"]    = []
    state["emails_file"] = None
    state["report_file"] = None

    thread = threading.Thread(
        target=_scrape_thread,
        args=(company, city, country),
        daemon=True
    )
    thread.start()
    return jsonify({"ok": True})

def _scrape_thread(company, city, country):
    try:
        log(f"🚀 Démarrage scraping : {company} / {city} / {country}")
        result = run_scraper(company, city, country, log_fn=log)
        state["company"]     = company
        state["profiles"]    = result.get("profiles", [])
        state["emails_file"] = result.get("emails_file")
        state["report_file"] = result.get("report_file")
        log(f"✅ Scraping terminé : {len(state['profiles'])} profils")
        save_persisted_state()
        log("💾 Résultats sauvegardés — ils seront toujours là si tu rouvres la page")
    except Exception as e:
        log(f"❌ Erreur scraping : {e}")
    finally:
        state["scraping"] = False

@app.route("/api/start-send", methods=["POST"])
def start_send():
    if state["sending"]:
        return jsonify({"error": "Envoi déjà en cours"}), 400

    data         = request.json
    cv_path      = data.get("cv_path", "").strip()
    body_tpl     = data.get("body_template", "").strip()
    subject_tpl  = data.get("subject_template", "Candidature spontanée – {poste}").strip()
    test_mode    = data.get("test_mode", True)
    test_email   = data.get("test_email", "mouedrhiri492@gmail.com")
    chrome_profile = data.get("chrome_profile",
        r"C:\GmailBotProfile")
    profile_dir  = data.get("profile_dir", "")

    profiles = state["profiles"]
    if not profiles:
        return jsonify({"error": "Aucun profil — lancez d'abord le scraping"}), 400
    if not cv_path:
        return jsonify({"error": "Chemin du CV requis"}), 400
    if not body_tpl:
        return jsonify({"error": "Template du body requis"}), 400

    state["sending"] = True

    thread = threading.Thread(
        target=_send_thread,
        args=(profiles, cv_path, body_tpl, subject_tpl,
              test_mode, test_email, chrome_profile, profile_dir),
        daemon=True
    )
    thread.start()
    return jsonify({"ok": True})

def _send_thread(profiles, cv_path, body_tpl, subject_tpl,
                 test_mode, test_email, chrome_profile, profile_dir):
    try:
        log(f"📧 Démarrage envoi — {'MODE TEST' if test_mode else 'MODE RÉEL'}")
        run_gmail_bot(
            profiles       = profiles,
            cv_path        = cv_path,
            body_template  = body_tpl,
            subject_tpl    = subject_tpl,
            test_mode      = test_mode,
            test_email     = test_email,
            chrome_profile = chrome_profile,
            profile_dir    = profile_dir,
            log_fn         = log,
        )
        log("✅ Envoi terminé")
    except Exception as e:
        log(f"❌ Erreur envoi : {e}")
    finally:
        state["sending"] = False

@app.route("/api/status")
def status():
    return jsonify({
        "scraping"    : state["scraping"],
        "sending"     : state["sending"],
        "logs"        : state["logs"][-100:],
        "company"     : state.get("company", ""),
        "profiles"    : state["profiles"],
        "emails_file" : state["emails_file"],
        "report_file" : state["report_file"],
    })

@app.route("/api/download/<ftype>")
def download(ftype):
    f = state.get(f"{ftype}_file")
    if f and os.path.exists(f):
        return send_file(f, as_attachment=True)
    return jsonify({"error": "Fichier introuvable"}), 404

@app.route("/api/clear")
def clear():
    state["logs"]        = []
    state["company"]     = ""
    state["profiles"]    = []
    state["emails_file"] = None
    state["report_file"] = None
    try:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
    except Exception:
        pass
    return jsonify({"ok": True})

if __name__ == "__main__":
    app.run(debug=True, port=5001, use_reloader=False)