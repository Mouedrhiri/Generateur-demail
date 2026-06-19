"""
scraper.py — LinkedIn scraper + génération de tous les patterns email

CORRECTIF apporté : chaque profil reçoit maintenant un champ
"email_variants" (liste de toutes les adresses prénom.nom, nom.prenom,
p.nom, etc.) directement utilisable par gmail_bot.py pour envoyer
TOUTES les variantes dans le même email.
"""

import asyncio, os, re, time
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
OUTPUT_DIR  = Path(__file__).parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

SITE_PAGES = [
    "", "/contact", "/about", "/a-propos", "/careers", "/emplois",
    "/press", "/presse", "/team", "/equipe", "/recrutement", "/nous-contacter",
]

# ─────────────────────────────────────────────
# UTILITAIRES
# ─────────────────────────────────────────────

def remove_emojis(s):
    return re.sub(
        r'[\U00010000-\U0010ffff'
        r'\U0001F600-\U0001F64F'
        r'\U0001F300-\U0001F5FF'
        r'\U0001F680-\U0001F6FF'
        r'\U0001F1E0-\U0001F1FF]',
        '', s, flags=re.UNICODE
    ).strip()

def is_complete_name(name):
    if not name or len(name) < 4: return False
    if re.match(r'^[A-Z]\.\s+\w+$|^[A-Z]\s+[A-Z](\s|$)', name): return False
    parts = [p for p in name.split() if len(p) >= 2]
    return len(parts) >= 2

def parse_linkedin_title(raw):
    clean = remove_emojis(raw)
    clean = re.sub(r'\s*\|\s*LinkedIn\s*$', '', clean, flags=re.I)
    clean = re.sub(r'\s*[-–]\s*LinkedIn\s*$', '', clean, flags=re.I)
    clean = re.sub(r'\s*@\s*LinkedIn\s*$', '', clean, flags=re.I).strip()

    parts = re.split(r'\s*[-–|@]\s*', clean)
    if len(parts) < 2: return None

    name = parts[0].strip()
    role = ' - '.join(parts[1:]).strip()
    if not is_complete_name(name): return None
    if not role or len(role) < 3: return None
    return {"name": name, "role": role}

def extract_emails(text):
    blacklist = ['sentry','noreply','no-reply','example','placeholder',
                 '.png','.jpg','.svg','.gif','wixpress','amazonaws']
    found = re.findall(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', text)
    return [e for e in found if not any(b in e.lower() for b in blacklist)]

def normalize(s):
    import unicodedata
    s = unicodedata.normalize('NFD', s.lower())
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    return re.sub(r'[^a-z0-9]', '', s)

# ─────────────────────────────────────────────
# TOUS LES PATTERNS EMAIL
# ─────────────────────────────────────────────

def generate_all_email_variants(full_name, domain):
    """
    Génère TOUS les patterns possibles pour un nom + domaine.
    Retourne une liste de dicts {pattern, email}
    """
    parts = full_name.strip().split()
    if len(parts) < 2:
        return []

    prenom = normalize(parts[0])
    nom    = normalize(parts[-1])
    p1     = prenom[0] if prenom else ''
    n1     = nom[0]    if nom    else ''

    variants = [
        ("prenom.nom",      f"{prenom}.{nom}@{domain}"),
        ("nom.prenom",      f"{nom}.{prenom}@{domain}"),
        ("prenom_nom",      f"{prenom}_{nom}@{domain}"),
        ("nom_prenom",      f"{nom}_{prenom}@{domain}"),
        ("prenom-nom",      f"{prenom}-{nom}@{domain}"),
        ("nom-prenom",      f"{nom}-{prenom}@{domain}"),
        ("prenomnom",       f"{prenom}{nom}@{domain}"),
        ("nomprenom",       f"{nom}{prenom}@{domain}"),
        ("p.nom",           f"{p1}.{nom}@{domain}"),
        ("pnom",            f"{p1}{nom}@{domain}"),
        ("prenom.n",        f"{prenom}.{n1}@{domain}"),
        ("prenomn",         f"{prenom}{n1}@{domain}"),
        ("prenom",          f"{prenom}@{domain}"),
        ("nom",             f"{nom}@{domain}"),
        ("p_nom",           f"{p1}_{nom}@{domain}"),
        ("nom.p",           f"{nom}.{p1}@{domain}"),
    ]

    # Dédupliquer
    seen   = set()
    result = []
    for pattern, email in variants:
        if email not in seen:
            seen.add(email)
            result.append({"pattern": pattern, "email": email})
    return result

def detect_dominant_pattern(public_emails):
    generic = {'contact','info','hello','bonjour','recrutement','rh','hr',
               'jobs','candidature','presse','press','media','support','admin'}
    personal = [e for e in public_emails
                if e.split('@')[0].lower() not in generic]
    if not personal:
        return None

    counts = {"prenom.nom":0,"nom.prenom":0,"prenom_nom":0,"pnom":0,"prenom":0}
    domain = ''
    for e in personal:
        local, d = e.split('@')[0], e.split('@')[1] if '@' in e else ('','')
        domain = d
        if re.match(r'^[a-z]+\.[a-z]+$', local):
            # prenom.nom ou nom.prenom → on ne peut pas savoir, compte les deux
            counts["prenom.nom"] += 1
        elif '_' in local:   counts["prenom_nom"] += 1
        elif len(local) <= 8 and re.match(r'^[a-z]{1}[a-z]+$', local):
            counts["pnom"] += 1
        else:
            counts["prenom"] += 1

    best = max(counts, key=counts.get)
    return {"pattern": best, "domain": domain}

# ─────────────────────────────────────────────
# SCAN SITE OFFICIEL
# ─────────────────────────────────────────────

def find_company_website(company, country, log_fn=print):
    log_fn(f"🌐 Recherche du site de '{company}'...")
    slug = normalize(company)
    candidates = [
        f"https://www.{slug}.com", f"https://www.{slug}.fr",
        f"https://{slug}.com",     f"https://{slug}.fr",
        f"https://www.{slug}-group.com",
    ]
    headers = {"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}
    for url in candidates:
        try:
            r = requests.get(url, timeout=6, headers=headers,
                             allow_redirects=True)
            if r.status_code < 400 and slug[:5] in r.text.lower():
                origin = f"{urlparse(r.url).scheme}://{urlparse(r.url).netloc}"
                log_fn(f"   ✅ Site : {origin}")
                return origin
        except Exception:
            pass
    log_fn("   ❌ Site introuvable")
    return None

def scan_emails(base_url, log_fn=print):
    log_fn(f"📧 Scan emails sur {base_url}...")
    all_emails, sources = {}, {}
    headers = {"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}
    for page in SITE_PAGES:
        url = f"{base_url}{page}"
        try:
            time.sleep(0.8)
            r = requests.get(url, timeout=10, headers=headers,
                             allow_redirects=True)
            if r.status_code >= 400:
                continue
            soup   = BeautifulSoup(r.text, "html.parser")
            text   = soup.get_text(" ")
            mails  = extract_emails(text)
            mails += [a['href'].replace('mailto:','').split('?')[0]
                      for a in soup.select('a[href^="mailto:"]')]
            for m in set(mails):
                if m not in all_emails:
                    all_emails[m] = True
                    sources[m]    = url
                    log_fn(f"   📄 {page or '/'} → {m}")
        except Exception:
            pass
    log_fn(f"   ✅ {len(all_emails)} email(s) public(s)")
    return list(all_emails.keys()), sources

# ─────────────────────────────────────────────
# PLAYWRIGHT — SCRAPING LINKEDIN
# ─────────────────────────────────────────────

async def scrape_linkedin_async(company, city, country, log_fn=print):
    roles = ('"chargé de recrutement" OR "chargée de recrutement" OR '
             'recruteur OR "talent acquisition" OR RH OR manager OR DRH')
    loc   = " ".join(filter(None, [city, country]))
    query = f'site:linkedin.com/in ("{company}" AND ({roles})) {loc}'.strip()

    log_fn(f"🔍 Requête : {query}")

    results = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--start-maximized",
            ],
        )
        ctx = await browser.new_context(
            user_agent=UA,
            locale="fr-FR",
            timezone_id="Europe/Paris",
            viewport={"width": 1400, "height": 900},
            extra_http_headers={"Accept-Language": "fr-FR,fr;q=0.9"},
        )
        await ctx.add_init_script("""
            delete navigator.__proto__.webdriver;
            window.chrome = { runtime: {} };
            Object.defineProperty(navigator, 'plugins',   { get: () => [1,2,3,4,5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR','fr','en'] });
        """)
        page = await ctx.new_page()

        cookies_accepted = False
        page_num         = 0   # page courante Google
        has_more         = True

        while has_more:
            start         = page_num * 10
            encoded_query = requests.utils.quote(query)
            url = (f"https://www.google.com/search"
                   f"?q={encoded_query}&num=10&hl=fr&gl=fr&pws=0&filter=0&start={start}")

            log_fn(f"\n📄 Page Google {page_num + 1} (start={start})...")

            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(5000 + (page_num * 500))

            # ── Accepter cookies (1ère page seulement) ────────────────────
            if not cookies_accepted:
                for sel in ['#L2AGLb',
                            'button:has-text("Tout accepter")',
                            'button:has-text("Accept all")',
                            '[aria-label="Tout accepter"]']:
                    try:
                        btn = await page.query_selector(sel)
                        if btn:
                            await btn.click()
                            await page.wait_for_timeout(2000)
                            cookies_accepted = True
                            log_fn("🍪 Cookies acceptés")
                            break
                    except Exception:
                        pass

            # ── Détection CAPTCHA avec attente humaine ────────────────────
            while True:
                title   = await page.title()
                content = await page.content()
                is_captcha = (
                    "captcha"           in title.lower()   or
                    "unusual traffic"   in title.lower()   or
                    "avant de continuer" in title.lower()  or
                    "recaptcha"         in content.lower() or
                    "g-recaptcha"       in content.lower()
                )
                if not is_captcha:
                    break

                log_fn("🔒 CAPTCHA détecté — résous-le dans le navigateur...")
                log_fn("⏳ En attente de résolution (pas de timeout)...")

                # Attend que les résultats Google apparaissent (h3.LC20lb)
                # Vérifie toutes les 3 secondes, sans limite de temps
                while True:
                    await page.wait_for_timeout(3000)
                    try:
                        el = await page.query_selector("h3.LC20lb, #search, #rso")
                        if el:
                            log_fn("✅ CAPTCHA résolu, reprise...")
                            await page.wait_for_timeout(2000)
                            break
                    except Exception:
                        pass
                break   # sort de la boucle captcha

            # ── Extraction des résultats ──────────────────────────────────
            page_results = await page.evaluate("""() => {
                const items = [];
                const seen  = new Set();

                const add = (href, title) => {
                    title = (title || '').trim();
                    if (!href || !title || seen.has(href)) return;
                    seen.add(href);
                    items.push({ url: href, title });
                };

                // Méthode 1 : h3.LC20lb (classe exacte Google)
                document.querySelectorAll('h3.LC20lb').forEach(h3 => {
                    const title = (h3.innerText || h3.textContent || '').trim();
                    if (title.length < 5) return;
                    let node = h3.parentElement;
                    for (let i = 0; i < 10; i++) {
                        if (!node) break;
                        if (node.tagName === 'A' && node.href) { add(node.href, title); return; }
                        const a = node.querySelector('a[href]');
                        if (a && a.href) { add(a.href, title); return; }
                        node = node.parentElement;
                    }
                });

                // Méthode 2 : tous les h3
                document.querySelectorAll('h3').forEach(h3 => {
                    const title = (h3.innerText || h3.textContent || '').trim();
                    if (title.length < 5) return;
                    let node = h3.parentElement;
                    for (let i = 0; i < 10; i++) {
                        if (!node) break;
                        if (node.tagName === 'A' && node.href) { add(node.href, title); return; }
                        const a = node.querySelector('a[href]');
                        if (a && a.href) { add(a.href, title); return; }
                        node = node.parentElement;
                    }
                });

                // Méthode 3 : liens directs linkedin.com/in
                document.querySelectorAll('a[href*="linkedin.com/in"]').forEach(a => {
                    const h3    = a.querySelector('h3') || a.closest('div')?.querySelector('h3');
                    const title = (h3?.innerText || h3?.textContent || a.innerText || '').trim();
                    if (title.length > 5) add(a.href, title);
                });

                return items;
            }""")

            linked_in = [r for r in page_results if "linkedin.com/in/" in r["url"]]
            log_fn(f"   → {len(linked_in)} profils LinkedIn ({len(page_results)} résultats totaux)")

            if linked_in:
                for r in linked_in:
                    log_fn(f"      ✓ {r['title'][:70]}")
            elif page_results:
                log_fn("   ⚠️ Résultats trouvés mais pas LinkedIn :")
                for r in page_results[:3]:
                    log_fn(f"      → {r['url'][:80]}")
            else:
                log_fn("   ❌ Aucun résultat extrait")

            results.extend(linked_in)

            # ── Vérifier s'il y a une page suivante ──────────────────────
            has_next = await page.evaluate("""() => {
                return !!(
                    document.querySelector('#pnnext') ||
                    document.querySelector('a[aria-label="Page suivante"]') ||
                    document.querySelector('td.b:last-child a') ||
                    [...document.querySelectorAll('a')].some(a =>
                        (a.getAttribute('aria-label') || '').toLowerCase().includes('suivant') ||
                        a.id === 'pnnext'
                    )
                );
            }""")

            if not has_next:
                log_fn("⏹ Dernière page atteinte.")
                has_more = False
            else:
                page_num += 1
                # Délai humain croissant entre les pages
                delay = 4000 + (page_num * 300) + int(2000 * __import__('random').random())
                log_fn(f"⏳ Pause {delay//1000}s avant page suivante...")
                await page.wait_for_timeout(delay)

        await browser.close()

    log_fn(f"\n✅ Total brut : {len(results)} profils collectés")
    return results

def scrape_linkedin(company, city, country, log_fn=print):
    return asyncio.run(scrape_linkedin_async(company, city, country, log_fn))

# ─────────────────────────────────────────────
# NETTOYAGE
# ─────────────────────────────────────────────

def clean_results(raw, log_fn=print):
    log_fn("🧹 Nettoyage...")
    seen_urls, seen_names, cleaned = set(), set(), []
    for r in raw:
        url   = r["url"].split("?")[0].lower()
        title = r.get("title","")
        if url in seen_urls: continue
        seen_urls.add(url)
        parsed = parse_linkedin_title(title)
        if not parsed: continue
        key = parsed["name"].lower().replace(" ","")
        if key in seen_names: continue
        seen_names.add(key)
        cleaned.append({
            "name": parsed["name"],
            "role": parsed["role"],
            "url" : r["url"].split("?")[0],
        })
    log_fn(f"   ✅ {len(cleaned)} profils valides")
    return cleaned

# ─────────────────────────────────────────────
# GÉNÉRATION FICHIERS
# ─────────────────────────────────────────────

def generate_files(company, profiles, public_emails, email_sources, site_url, log_fn=print):
    ts       = time.strftime("%Y%m%d_%H%M%S")
    safe     = re.sub(r'[^a-zA-Z0-9_-]', '_', company)

    # Détecter domaine
    domain = None
    if public_emails:
        from collections import Counter
        doms   = [e.split('@')[1] for e in public_emails if '@' in e]
        domain = Counter(doms).most_common(1)[0][0] if doms else None
    if not domain and site_url:
        domain = urlparse(site_url).netloc.replace("www.", "")

    dominant = detect_dominant_pattern(public_emails) if public_emails else None

    # ── Fichier emails TXT ────────────────────────────────────────────────
    emails_path = OUTPUT_DIR / f"emails_{safe}_{ts}.txt"
    lines_email = []
    lines_email.append("═" * 65)
    lines_email.append(f"  EMAILS PRÉDITS — {company.upper()}")
    lines_email.append(f"  Généré le {time.strftime('%d/%m/%Y %H:%M')}")
    lines_email.append("═" * 65)
    lines_email.append("")

    if dominant:
        lines_email.append(f"  Pattern dominant détecté : {dominant['pattern']}")
        lines_email.append(f"  Domaine                  : {domain}")
        lines_email.append("")

    for p in profiles:
        lines_email.append(f"── {p['name']} ({p['role']}) ──")
        if domain:
            variants = generate_all_email_variants(p["name"], domain)
            # 🔧 Correctif : on attache la liste des adresses au profil
            # lui-même pour que gmail_bot.py puisse les envoyer TOUTES
            # dans le même email, sans devoir régénérer le pattern.
            p["email_variants"] = [v["email"] for v in variants]
            for v in variants:
                lines_email.append(f"  {v['pattern']:<18} {v['email']}")
        else:
            p["email_variants"] = []
        lines_email.append("")

    emails_path.write_text("\n".join(lines_email), encoding="utf-8")
    log_fn(f"📁 Fichier emails : {emails_path}")

    # ── Rapport complet TXT ───────────────────────────────────────────────
    report_path  = OUTPUT_DIR / f"rapport_{safe}_{ts}.txt"
    lines_report = []
    sep  = "═" * 65
    sep2 = "─" * 65
    lines_report += [
        sep,
        "  RAPPORT DE PROSPECTION RH",
        sep,
        f"  Entreprise : {company}",
        f"  Site       : {site_url or 'N/A'}",
        f"  Date       : {time.strftime('%d/%m/%Y %H:%M')}",
        sep, "",
        sep2,
        f"  SECTION 1 — PROFILS LINKEDIN  ({len(profiles)} résultat(s))",
        sep2, "",
    ]

    if not profiles:
        lines_report += ["  Aucun profil trouvé.", ""]
    else:
        for i, p in enumerate(profiles, 1):
            lines_report.append(f"  [{i:02d}] {p['name']}")
            lines_report.append(f"       Poste   : {p['role']}")
            lines_report.append(f"       Profil  : {p['url']}")
            if domain:
                best = generate_all_email_variants(p["name"], domain)
                if dominant:
                    pat   = dominant["pattern"]
                    match = next((v for v in best if v["pattern"] == pat), best[0] if best else None)
                    if match:
                        lines_report.append(f"       Email ★ : {match['email']}  (pattern {pat})")
                lines_report.append(f"       Tous emails : voir fichier emails_*.txt")
            lines_report.append("")

    lines_report += [
        sep2,
        f"  SECTION 2 — EMAILS PUBLICS  ({len(public_emails)} trouvé(s))",
        sep2, "",
    ]
    for e in public_emails:
        src = email_sources.get(e,"")
        lines_report.append(f"  • {e}  ←  {src}")
    lines_report += ["", sep, "  Fin du rapport", sep]

    report_path.write_text("\n".join(lines_report), encoding="utf-8")
    log_fn(f"📁 Rapport        : {report_path}")

    return str(emails_path), str(report_path)

# ─────────────────────────────────────────────
# POINT D'ENTRÉE PRINCIPAL
# ─────────────────────────────────────────────

def run_scraper(company, city, country, log_fn=print):
    site_url      = find_company_website(company, country, log_fn)
    public_emails, email_sources = [], {}
    if site_url:
        public_emails, email_sources = scan_emails(site_url, log_fn)

    raw      = scrape_linkedin(company, city, country, log_fn)
    profiles = clean_results(raw, log_fn)

    emails_file, report_file = generate_files(
        company, profiles, public_emails, email_sources, site_url, log_fn
    )
    # ⚠️ generate_files() mute "profiles" en place en ajoutant
    # p["email_variants"] à chaque profil — c'est ce champ que
    # gmail_bot.py utilise pour envoyer toutes les variantes
    # dans le même email.

    return {
        "profiles"    : profiles,
        "emails_file" : emails_file,
        "report_file" : report_file,
    }