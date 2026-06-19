"""
gmail_bot.py — Ouvre Gmail avec un profil Chrome DÉDIÉ (pas ton profil
personnel) et envoie UN SEUL email par profil LinkedIn, avec TOUTES les
variantes d'email (prenom.nom, nom.prenom, p.nom, ...) en destinataires
du même message.

POURQUOI UN PROFIL DÉDIÉ (et pas ton "Profile 2" personnel) ?
Quand on pointe Playwright vers le dossier "User Data" PARTAGÉ qui contient
plusieurs profils (Default, Profile 1, Profile 2...) avec l'argument
--profile-directory, Chrome ouvre en interne un sélecteur de profil /
une page cachée que Playwright ne pilote pas. Le script croit naviguer
correctement, mais en réalité il pilote une page invisible en arrière-plan,
tandis que la fenêtre VISIBLE reste bloquée sur about:blank pour toujours.

Avec un dossier dédié et neuf, il n'y a qu'UN SEUL profil dans ce dossier :
plus de sélecteur, plus d'ambiguïté, Playwright contrôle directement la
seule page existante.

Conséquence : ce profil neuf n'est pas connecté à Gmail au premier lancement.
Le script s'arrête alors sur la page de connexion Google et ATTEND que tu
te connectes manuellement dans la fenêtre ouverte (comme pour un CAPTCHA).
Une fois connecté, la session est sauvegardée dans ce dossier pour de bon.
"""

import asyncio, os, time, re, sys, subprocess
from pathlib import Path
from playwright.async_api import async_playwright

# ─────────────────────────────────────────────
# FERMETURE DE CHROME EXISTANT (utile si un run précédent a planté
# et laissé un process Chrome qui verrouille le dossier dédié)
# ─────────────────────────────────────────────

def _kill_existing_chrome(log_fn=print):
    try:
        if sys.platform.startswith("win"):
            result = subprocess.run(
                ["taskkill", "/F", "/IM", "chrome.exe", "/T"],
                capture_output=True, text=True
            )
        else:
            result = subprocess.run(
                ["pkill", "-f", "Google Chrome"],
                capture_output=True, text=True
            )
        if result.returncode == 0:
            log_fn("   Instances Chrome existantes fermées")
            time.sleep(2)
        else:
            log_fn("   Aucune instance Chrome a fermer (ou deja fermee)")
    except Exception as e:
        log_fn(f"   Impossible de fermer Chrome automatiquement : {e}")

# ─────────────────────────────────────────────
# TEMPLATE HELPERS
# ─────────────────────────────────────────────

def fill_template(template: str, name: str, role: str, company: str = "") -> str:
    parts  = name.strip().split()
    prenom = parts[0]  if parts else name
    nom    = parts[-1] if len(parts) > 1 else ""
    return (template
            .replace("{nom}",        nom)
            .replace("{prenom}",     prenom)
            .replace("{nom_complet}", name)
            .replace("{poste}",      role)
            .replace("{entreprise}", company))

# ─────────────────────────────────────────────
# GMAIL BOT
# ─────────────────────────────────────────────

async def send_emails_async(
    profiles,
    cv_path,
    body_template,
    subject_tpl,
    test_mode,
    test_email,
    chrome_profile,
    profile_dir,          # conserve pour compat avec app.py, mais PLUS UTILISE
    company,
    log_fn=print,
):
    cv_path = Path(cv_path)
    if not cv_path.exists():
        log_fn(f"CV introuvable : {cv_path}")
        return

    log_fn("Fermeture des instances Chrome existantes...")
    _kill_existing_chrome(log_fn)

    log_fn(f"Ouverture Chrome - profil DEDIE : {chrome_profile}")
    if profile_dir:
        log_fn("   Le parametre 'Dossier profil' (Profile X) est ignore : "
               "on utilise desormais un dossier dedie au lieu de ton Chrome personnel.")
    log_fn(f"   Mode : {'TEST -> ' + test_email if test_mode else 'REEL'}")

    Path(chrome_profile).mkdir(parents=True, exist_ok=True)

    async with async_playwright() as pw:
        # IMPORTANT : pas de --profile-directory ici. chrome_profile
        # doit etre un dossier dedie (ex: C:\GmailBotProfile), PAS le
        # dossier "User Data" partage avec ton Chrome perso.
        browser = await pw.chromium.launch_persistent_context(
            user_data_dir = chrome_profile,
            channel       = "chrome",
            headless      = False,
            args          = [
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--start-maximized",
            ],
        )

        page = browser.pages[0] if browser.pages else await browser.new_page()

        log_fn(f"   {len(browser.pages)} page(s) ouverte(s) au lancement")
        for p in browser.pages:
            log_fn(f"      -> {p.url}")

        await page.goto("https://mail.google.com/mail/u/0/#inbox",
                        wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)

        if "accounts.google.com" in page.url or "ServiceLogin" in page.url or "signin" in page.url:
            log_fn("\nCe profil Chrome n'est pas encore connecte a Gmail.")
            log_fn("   Connecte-toi MANUELLEMENT dans la fenetre Chrome ouverte")
            log_fn("      (email + mot de passe + 2FA si besoin).")
            log_fn("   Le script reprend automatiquement une fois la connexion faite "
                   "(pas de limite de temps)...")
            while "mail.google.com/mail" not in page.url:
                await page.wait_for_timeout(2000)
            log_fn("Connecte ! La session est sauvegardee - plus besoin de "
                   "se reconnecter aux prochains lancements.\n")
        else:
            log_fn("Gmail ouvert (deja connecte)")

        targets = profiles if not test_mode else [
            {"name": "Test Destinataire", "role": "Chargé de recrutement",
             "url": "", "_test_email": test_email}
        ]

        for i, profile in enumerate(targets, 1):
            name    = profile["name"]
            role    = profile["role"]

            if test_mode:
                to_emails = [profile.get("_test_email", test_email)]
            else:
                to_emails = profile.get("email_variants") or []
                if not to_emails:
                    log_fn(f"   [{i}] {name} - aucune variante d'email generee, ignore")
                    continue

            subject = fill_template(subject_tpl, name, role, company)
            body    = fill_template(body_template, name, role, company)

            log_fn(f"\n[{i}/{len(targets)}] {name} - {len(to_emails)} adresse(s) dans le meme email :")
            for e in to_emails:
                log_fn(f"      - {e}")

            try:
                await _click_compose(page, log_fn)
                await page.wait_for_timeout(2000)

                await _fill_to(page, to_emails, log_fn)
                await page.wait_for_timeout(1000)

                await _fill_subject(page, subject, log_fn)
                await page.wait_for_timeout(500)

                await _fill_body(page, body, log_fn)
                await page.wait_for_timeout(500)

                await _attach_file(page, str(cv_path), log_fn)
                await page.wait_for_timeout(3000)

                await _click_send(page, log_fn)
                await page.wait_for_timeout(2000)

                log_fn(f"   Email envoye pour {name} ({len(to_emails)} destinataires)")

                if i < len(targets):
                    wait = 5 + (i % 3) * 2
                    log_fn(f"   Pause {wait}s...")
                    await page.wait_for_timeout(wait * 1000)

            except Exception as e:
                log_fn(f"   Erreur pour {name} : {e}")
                try:
                    discard = await page.query_selector('[aria-label*="iscard"], [data-tooltip*="iscard"]')
                    if discard:
                        await discard.click()
                        await page.wait_for_timeout(1000)
                        confirm = await page.query_selector('button:has-text("Discard")')
                        if confirm: await confirm.click()
                except Exception:
                    pass

        await browser.close()
        log_fn("\nTous les emails ont ete traites")

# ─────────────────────────────────────────────
# ACTIONS GMAIL
# ─────────────────────────────────────────────

async def _click_compose(page, log_fn):
    selectors = [
        'div.T-I.T-I-KE.L3',
        '[gh="cm"]',
        'div[jslog*="20510"]',
        '.T-I-KE',
        'div:has-text("Compose")',
        'div:has-text("Nouveau message")',
    ]
    for sel in selectors:
        try:
            btn = await page.query_selector(sel)
            if btn:
                await btn.click()
                log_fn("   Compose clique")
                return
        except Exception:
            pass
    raise Exception("Bouton Compose introuvable")

async def _fill_to(page, emails, log_fn):
    if isinstance(emails, str):
        emails = [emails]

    selectors = [
        'input[aria-label="To recipients"]',
        'input[aria-label="Destinataires"]',
        'input.agP.aFw',
        '[peoplekit-id="BbVjBd"]',
        'input[name="to"]',
    ]
    for sel in selectors:
        try:
            inp = await page.query_selector(sel)
            if inp:
                await inp.click()
                for email in emails:
                    await page.keyboard.type(email)
                    await page.keyboard.press(",")
                    await page.wait_for_timeout(150)
                await page.keyboard.press("Tab")
                log_fn(f"   {len(emails)} destinataire(s) ajoute(s) dans le meme email")
                return
        except Exception:
            pass
    raise Exception("Champ To introuvable")

async def _fill_subject(page, subject, log_fn):
    selectors = [
        'input[name="subjectbox"]',
        'input[aria-label="Subject"]',
        'input[aria-label="Objet"]',
        'input.aoT',
        '#\\:qg',
    ]
    for sel in selectors:
        try:
            inp = await page.query_selector(sel)
            if inp:
                await inp.click()
                await inp.fill(subject)
                log_fn(f"   Objet : {subject[:50]}")
                return
        except Exception:
            pass
    raise Exception("Champ Subject introuvable")

async def _fill_body(page, body, log_fn):
    selectors = [
        'div[aria-label="Message Body"]',
        'div[aria-label="Corps du message"]',
        'div.Am.aiL.Al.editable',
        'div[g_editable="true"]',
        '[contenteditable="true"]',
    ]
    for sel in selectors:
        try:
            el = await page.query_selector(sel)
            if el:
                await el.click()
                await el.fill(body)
                log_fn("   Body rempli")
                return
        except Exception:
            pass
    raise Exception("Champ Body introuvable")

async def _attach_file(page, cv_path, log_fn):
    try:
        file_input = await page.query_selector('input[type="file"]')
        if file_input:
            await file_input.set_input_files(cv_path)
            log_fn(f"   CV attache : {Path(cv_path).name}")
            return
    except Exception:
        pass

    selectors = [
        'div.a1.aaA.aMZ',
        '[aria-label*="Attach"]',
        '[aria-label*="Joindre"]',
        '[data-tooltip*="Attach"]',
        'div.wG.J-Z-I',
    ]
    for sel in selectors:
        try:
            btn = await page.query_selector(sel)
            if btn:
                async with page.expect_file_chooser() as fc_info:
                    await btn.click()
                file_chooser = await fc_info.value
                await file_chooser.set_files(cv_path)
                log_fn(f"   CV attache via trombone : {Path(cv_path).name}")
                return
        except Exception:
            pass

    log_fn("   Impossible d'attacher le CV automatiquement")

async def _click_send(page, log_fn):
    selectors = [
        'div[aria-label*="Send"]',
        'div[aria-label*="Envoyer"]',
        'div.T-I.J-J5-Ji.aoO',
        '[data-tooltip*="Send"]',
        '[data-tooltip*="Envoyer"]',
        'div[jslog*="32601"]',
    ]
    for sel in selectors:
        try:
            btn = await page.query_selector(sel)
            if btn:
                await btn.click()
                log_fn("   Envoye !")
                return
        except Exception:
            pass
    await page.keyboard.press("Control+Enter")
    log_fn("   Envoye via Ctrl+Enter")

# ─────────────────────────────────────────────
# POINT D'ENTRÉE
# ─────────────────────────────────────────────

def run_gmail_bot(
    profiles,
    cv_path,
    body_template,
    subject_tpl,
    test_mode,
    test_email,
    chrome_profile,
    profile_dir,
    company="",
    log_fn=print,
):
    asyncio.run(send_emails_async(
        profiles       = profiles,
        cv_path        = cv_path,
        body_template  = body_template,
        subject_tpl    = subject_tpl,
        test_mode      = test_mode,
        test_email     = test_email,
        chrome_profile = chrome_profile,
        profile_dir    = profile_dir,
        company        = company,
        log_fn         = log_fn,
    ))