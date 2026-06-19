#!/usr/bin/env node

/**
 * LinkedIn Recruiter & Company Email Scraper v2
 * ─────────────────────────────────────────────
 * Usage :
 *   node scraper.js --company "Assystem" [--city "Paris"] [--country "France"] [--pages 3]
 *
 * Modes de recherche LinkedIn (dans l'ordre de priorité) :
 *   1. Google Custom Search API  (si GOOGLE_API_KEY + GOOGLE_CX sont définis dans .env)
 *   2. Playwright headless       (fallback automatique)
 *
 * Variables d'environnement optionnelles (.env) :
 *   GOOGLE_API_KEY=AIza...          → clé API Google Cloud (Custom Search)
 *   GOOGLE_CX=017...                → ID du moteur de recherche Custom Search
 *
 * Installation :
 *   npm install playwright axios cheerio dotenv
 *   npx playwright install chromium
 */

// ─────────────────────────────────────────────
// DÉPENDANCES
// ─────────────────────────────────────────────
const { chromium } = require('playwright');
const axios        = require('axios');
const cheerio      = require('cheerio');
const fs           = require('fs');
const path         = require('path');

// Charge .env si présent (GOOGLE_API_KEY, GOOGLE_CX)
try { require('dotenv').config(); } catch (_) { /* dotenv optionnel */ }

// ─────────────────────────────────────────────
// CONFIGURATION
// ─────────────────────────────────────────────
const CONFIG = {
  minDelay      : 3000,
  maxDelay      : 6000,
  pageDelay     : 5000,
  axiosTimeout  : 12000,
  maxGooglePages: 3,
  maxResults    : 50,
  debugScreenshot: true,   // met à false pour désactiver les screenshots de debug
  sitePages: [
    '', '/contact', '/about', '/a-propos', '/careers', '/emplois',
    '/press', '/presse', '/team', '/equipe', '/recrutement', '/nous-contacter',
  ],
  userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           + '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
};

// ─────────────────────────────────────────────
// UTILITAIRES
// ─────────────────────────────────────────────

const sleep       = (ms) => new Promise((r) => setTimeout(r, ms));
const randomDelay = ()   => sleep(CONFIG.minDelay + Math.random() * (CONFIG.maxDelay - CONFIG.minDelay));

/** Supprime les emojis */
const removeEmojis = (str) =>
  str
    .replace(/[\u{1F000}-\u{1FFFF}]/gu, '')
    .replace(/[\u{2600}-\u{26FF}]/gu,   '')
    .replace(/[\u{2700}-\u{27BF}]/gu,   '')
    .replace(/[\u{FE00}-\u{FEFF}]/gu,   '')
    .replace(/[\u{1F900}-\u{1F9FF}]/gu, '')
    .replace(/\uD83C[\uDF00-\uDFFF]/g,  '')
    .replace(/\uD83D[\uDC00-\uDE4F]/g,  '')
    .replace(/\uD83D[\uDE80-\uDEFF]/g,  '')
    .trim();

/** Vérifie qu'un nom est complet (rejette "J. Dupont", "M L", etc.) */
const isCompleteName = (name) => {
  if (!name || name.length < 4) return false;
  if (/^[A-Z]\.\s+\w+$|^[A-Z]\s+[A-Z](\s|$)|^[A-Z]{1}\.\s/.test(name)) return false;
  const parts = name.split(/\s+/).filter((p) => p.length >= 2);
  return parts.length >= 2;
};

/** Parse "Prénom Nom - Poste - Entreprise | LinkedIn" */
const parseLinkedInTitle = (rawTitle) => {
  const clean = removeEmojis(rawTitle)
    .replace(/\s*\|\s*LinkedIn\s*$/i, '')
    .replace(/\s*[-–]\s*LinkedIn\s*$/i, '')
    .replace(/\s*@\s*LinkedIn\s*$/i, '')
    .trim();

  const parts = clean.split(/\s*[-–|@]\s*/);
  if (parts.length < 2) return null;

  const name = parts[0].trim();
  const role = parts.slice(1).join(' - ').trim();

  if (!isCompleteName(name)) return null;
  if (!role || role.length < 3) return null;

  return { name, role };
};

/** Extrait les emails d'un bloc de texte */
const extractEmails = (text) => {
  const emailRegex = /[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}/g;
  const blacklist  = ['sentry','noreply','no-reply','example','placeholder',
                      '.png','.jpg','.svg','.gif','wixpress','amazonaws'];
  return (text.match(emailRegex) || []).filter(
    (e) => !blacklist.some((b) => e.toLowerCase().includes(b))
  );
};

/** Normalise prénom/nom pour construire un email */
const normalize = (str) =>
  str
    .toLowerCase()
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[^a-z0-9]/g, '');

/** Détecte le pattern dominant d'email à partir d'une liste */
const detectDominantPattern = (emails) => {
  const generic = ['contact','info','hello','bonjour','recrutement','rh','hr',
                   'jobs','candidature','presse','press','media','support','admin','direction'];

  const personal = emails.filter((e) => {
    const [local] = e.split('@');
    return local && !generic.some((g) => local.toLowerCase() === g);
  });

  if (personal.length === 0) return null;

  const counts = { dot: 0, underscore: 0, dash: 0, initial: 0, firstname: 0 };
  let domain = '';

  personal.forEach((e) => {
    const [local, d] = e.split('@');
    if (d) domain = d;
    if      (local.includes('.'))                     counts.dot++;
    else if (local.includes('_'))                     counts.underscore++;
    else if (local.includes('-'))                     counts.dash++;
    else if (/^[a-z]{1,3}[a-z]{2,}$/.test(local))   counts.initial++;
    else                                              counts.firstname++;
  });

  const max = Object.entries(counts).sort((a, b) => b[1] - a[1])[0];

  const patternMap = {
    dot       : 'prenom.nom',
    underscore: 'prenom_nom',
    dash      : 'prenom-nom',
    initial   : 'pnom',
    firstname : 'prenom',
  };

  return { pattern: patternMap[max[0]], domain };
};

/** Prédit un email à partir du nom complet et du pattern */
const predictEmail = (fullName, patternInfo) => {
  if (!patternInfo || !patternInfo.domain) return null;
  const parts = fullName.trim().split(/\s+/);
  if (parts.length < 2) return null;

  const prenom = normalize(parts[0]);
  const nom    = normalize(parts[parts.length - 1]);
  if (!prenom || !nom) return null;

  const { pattern, domain } = patternInfo;
  switch (pattern) {
    case 'prenom.nom' : return `${prenom}.${nom}@${domain}`;
    case 'prenom_nom' : return `${prenom}_${nom}@${domain}`;
    case 'prenom-nom' : return `${prenom}-${nom}@${domain}`;
    case 'pnom'       : return `${prenom[0]}${nom}@${domain}`;
    case 'prenom'     : return `${prenom}@${domain}`;
    default           : return null;
  }
};

/** Parse les arguments CLI */
const parseArgs = () => {
  const args   = process.argv.slice(2);
  const result = { company: null, city: null, country: 'France', pages: CONFIG.maxGooglePages };
  for (let i = 0; i < args.length; i++) {
    if      (args[i] === '--company' && args[i+1]) result.company = args[++i];
    else if (args[i] === '--city'    && args[i+1]) result.city    = args[++i];
    else if (args[i] === '--country' && args[i+1]) result.country = args[++i];
    else if (args[i] === '--pages'   && args[i+1]) result.pages   = parseInt(args[++i]) || 3;
  }
  return result;
};

// ─────────────────────────────────────────────
// ÉTAPE 1 — TROUVER LE SITE OFFICIEL
// ─────────────────────────────────────────────

async function findCompanyWebsite(company, country) {
  console.log(`\n🌐  Recherche du site officiel de "${company}"...`);

  const slug = company
    .toLowerCase()
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .replace(/[^a-z0-9]/g, '');

  const candidates = [
    `https://www.${slug}.com`,
    `https://www.${slug}.fr`,
    `https://${slug}.com`,
    `https://${slug}.fr`,
    `https://www.${slug}-group.com`,
    `https://www.${slug}group.com`,
  ];

  const headers = {
    'User-Agent'     : CONFIG.userAgent,
    'Accept-Language': 'fr-FR,fr;q=0.9',
    Accept           : 'text/html,application/xhtml+xml',
  };

  // Test direct des domaines candidats
  for (const url of candidates) {
    try {
      const res = await axios.get(url, {
        timeout      : 6000,
        headers,
        maxRedirects : 5,
        validateStatus: (s) => s < 400,
      });
      const text = (res.data || '').toLowerCase();
      if (text.includes(slug.slice(0, 5))) {
        const finalUrl = res.request?.res?.responseUrl || url;
        const base = new URL(finalUrl);
        console.log(`   ✅  Site trouvé directement : ${base.origin}`);
        return base.origin;
      }
    } catch (_) {}
  }

  // Fallback : Google via Playwright
  console.log('   ↳  Fallback Google pour trouver le site...');
  let browser;
  try {
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const ctx  = await browser.newContext({ userAgent: CONFIG.userAgent, locale: 'fr-FR' });
    const page = await ctx.newPage();

    const q = encodeURIComponent(`${company} site officiel ${country}`);
    await page.goto(`https://www.google.fr/search?q=${q}&num=5&hl=fr`, {
      waitUntil: 'domcontentloaded', timeout: 20000,
    });
    await sleep(2000);

    try {
      const btn = await page.$('#L2AGLb, button:has-text("Tout accepter")');
      if (btn) { await btn.click(); await sleep(1000); }
    } catch (_) {}

    const excluded = ['linkedin','facebook','twitter','instagram','youtube',
                      'indeed','glassdoor','wikipedia','societe.com','verif.com'];

    const found = await page.evaluate((excl) => {
      const links = Array.from(document.querySelectorAll('a[href]'));
      for (const a of links) {
        const href = a.href || '';
        if (href.startsWith('http') && !excl.some((e) => href.includes(e))) return href;
      }
      return null;
    }, excluded);

    if (found) {
      const base = new URL(found);
      console.log(`   ✅  Site trouvé via Google : ${base.origin}`);
      return base.origin;
    }
  } catch (err) {
    console.log(`   ⚠️   Google fallback échoué : ${err.message}`);
  } finally {
    if (browser) await browser.close();
  }

  console.log('   ❌  Site officiel introuvable');
  return null;
}

// ─────────────────────────────────────────────
// ÉTAPE 2 — SCAN EMAILS SUR LE SITE
// ─────────────────────────────────────────────

async function scanWebsiteForEmails(baseUrl) {
  console.log(`\n📧  Scan de ${baseUrl} pour les emails publics...`);

  const allEmails  = new Set();
  const emailSrcs  = new Map();
  const headers    = {
    'User-Agent'     : CONFIG.userAgent,
    'Accept-Language': 'fr-FR,fr;q=0.9',
    Accept           : 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
  };

  for (const pagePath of CONFIG.sitePages) {
    const url = `${baseUrl}${pagePath}`;
    try {
      await sleep(800 + Math.random() * 600);
      const res = await axios.get(url, {
        timeout      : CONFIG.axiosTimeout,
        headers,
        maxRedirects : 3,
        validateStatus: (s) => s < 400,
      });

      const $    = cheerio.load(res.data);
      const text = $('body').text();

      const hrefEmails = [];
      $('a[href^="mailto:"]').each((_, el) => {
        const href  = $(el).attr('href') || '';
        const email = href.replace('mailto:', '').split('?')[0].trim();
        if (email) hrefEmails.push(email);
      });

      const found = [...new Set([...extractEmails(text), ...hrefEmails])];
      if (found.length > 0) {
        console.log(`   📄  ${pagePath || '/'} → ${found.length} email(s)`);
        found.forEach((e) => {
          allEmails.add(e);
          if (!emailSrcs.has(e)) emailSrcs.set(e, url);
        });
      }
    } catch (err) {
      if (!err.response || err.response.status !== 404) {
        console.log(`   ⚠️   ${pagePath || '/'} : ${err.message.slice(0, 60)}`);
      }
    }
  }

  console.log(`   ✅  ${allEmails.size} email(s) public(s) trouvé(s)`);
  return { emails: [...allEmails], sources: emailSrcs };
}

// ─────────────────────────────────────────────
// ÉTAPE 3A — RECHERCHE VIA GOOGLE CUSTOM SEARCH API
// ─────────────────────────────────────────────

async function searchViaCustomSearchAPI(company, city, country, maxPages) {
  const API_KEY = process.env.GOOGLE_API_KEY;
  const CX      = process.env.GOOGLE_CX;

  if (!API_KEY || !CX) return null; // pas configuré → fallback Playwright

  console.log('\n🔍  Recherche LinkedIn via Google Custom Search API...');

  const roles        = '"chargé de recrutement" OR "chargée de recrutement" OR recruteur OR "talent acquisition" OR "HR" OR RH OR manager OR DRH';
  const locationPart = [city, country].filter(Boolean).join(' ');
  const query        = `site:linkedin.com/in "${company}" ${roles} ${locationPart}`.trim();

  console.log(`   Requête : ${query}`);

  const results = [];

  for (let page = 0; page < maxPages; page++) {
    const start = page * 10 + 1; // API commence à 1
    try {
      const res = await axios.get('https://www.googleapis.com/customsearch/v1', {
        params : { key: API_KEY, cx: CX, q: query, start, num: 10, hl: 'fr' },
        timeout: CONFIG.axiosTimeout,
      });

      const items = res.data.items || [];
      console.log(`   📄  Page ${page + 1} → ${items.length} résultat(s)`);

      items
        .filter((item) => item.link.includes('linkedin.com/in/'))
        .forEach((item) => results.push({ url: item.link, title: item.title }));

      if (items.length < 10) break; // plus de résultats
      await sleep(500);
    } catch (err) {
      const msg = err.response?.data?.error?.message || err.message;
      console.log(`   ⚠️   API erreur page ${page + 1} : ${msg}`);
      break;
    }
  }

  console.log(`   ✅  ${results.length} profils bruts via API`);
  return results;
}

// ─────────────────────────────────────────────
// ÉTAPE 3B — RECHERCHE VIA PLAYWRIGHT (FALLBACK)
// ─────────────────────────────────────────────

async function searchViaPlaywright(company, city, country, maxPages) {
  console.log('\n🔍  Recherche LinkedIn via Playwright + Google...');

  const roles        = '"chargé de recrutement" OR "chargée de recrutement" OR recruteur OR "talent acquisition" OR RH OR manager OR DRH';
  const locationPart = [city, country].filter(Boolean).join(' ');
  const baseQuery    = `site:linkedin.com/in ("${company}" AND (${roles})) ${locationPart}`.trim();

  console.log(`   Requête : ${baseQuery}`);
  console.log(`   Pages   : ${maxPages}`);

  let browser;
  const results = [];

  try {
    browser = await chromium.launch({
      headless: false,   // ← fenêtre visible pour résoudre le CAPTCHA manuellement
      args: [
        '--no-sandbox',
        '--disable-setuid-sandbox',
        '--disable-blink-features=AutomationControlled',
        '--disable-dev-shm-usage',
        '--disable-web-security',
        '--start-maximized',
      ],
    });

    const context = await browser.newContext({
      userAgent   : CONFIG.userAgent,
      locale      : 'fr-FR',
      timezoneId  : 'Europe/Paris',
      viewport    : { width: 1366, height: 768 },
      extraHTTPHeaders: {
        'Accept-Language': 'fr-FR,fr;q=0.9,en;q=0.8',
      },
    });

    // Masquage anti-détection
    await context.addInitScript(() => {
      delete navigator.__proto__.webdriver;
      window.chrome  = { runtime: {} };
      Object.defineProperty(navigator, 'plugins',  { get: () => [1, 2, 3, 4, 5] });
      Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR', 'fr', 'en'] });
    });

    const page = await context.newPage();
    let cookiesAccepted = false;

    for (let pageNum = 0; pageNum < maxPages; pageNum++) {
      const start        = pageNum * 10;
      const encodedQuery = encodeURIComponent(baseQuery);
      const url          = `https://www.google.com/search?q=${encodedQuery}&num=10&hl=fr&gl=fr&pws=0&filter=0&start=${start}`;

      console.log(`\n   📄  Page Google ${pageNum + 1}/${maxPages} (start=${start})...`);

      try {
        await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
        await sleep(CONFIG.pageDelay + Math.random() * 2000);

        // Screenshot de debug
        if (CONFIG.debugScreenshot) {
          const shot = path.join(process.cwd(), `debug_page${pageNum + 1}.png`);
          await page.screenshot({ path: shot, fullPage: false });
          console.log(`   📸  Screenshot : ${shot}`);
        }

        // Accepter les cookies (première page uniquement)
        if (!cookiesAccepted) {
          try {
            const selectors = [
              '#L2AGLb',
              'button:has-text("Tout accepter")',
              'button:has-text("Accept all")',
              '[aria-label="Tout accepter"]',
              'form:nth-child(2) button',
            ];
            for (const sel of selectors) {
              const btn = await page.$(sel).catch(() => null);
              if (btn) {
                await btn.click();
                await sleep(2000);
                cookiesAccepted = true;
                console.log('   🍪  Cookies acceptés');
                break;
              }
            }
          } catch (_) {}
        }

        // ── EXTRACTION ROBUSTE DES RÉSULTATS ──────────────────────────────
        const pageResults = await page.evaluate(() => {
          const items = [];
          const seen  = new Set();

          const addItem = (href, title) => {
            if (!href || !title || seen.has(href)) return;
            seen.add(href);
            items.push({ url: href, title: title.trim() });
          };

          // ── Méthode 1 : classe exacte Google "LC20lb" (confirmée dans le HTML) ──
          document.querySelectorAll('h3.LC20lb').forEach((h3) => {
            const title = (h3.innerText || h3.textContent || '').trim();
            if (!title || title.length < 5) return;

            // Remonter pour trouver le <a> le plus proche
            let node = h3.parentElement;
            for (let i = 0; i < 10; i++) {
              if (!node) break;
              if (node.tagName === 'A' && node.href) {
                addItem(node.href, title);
                return;
              }
              const a = node.querySelector('a[href]');
              if (a && a.href) {
                addItem(a.href, title);
                return;
              }
              node = node.parentElement;
            }
          });

          // ── Méthode 2 : tous les <h3> (au cas où Google change la classe) ──
          document.querySelectorAll('h3').forEach((h3) => {
            const title = (h3.innerText || h3.textContent || '').trim();
            if (!title || title.length < 5) return;

            let node = h3.parentElement;
            for (let i = 0; i < 10; i++) {
              if (!node) break;
              if (node.tagName === 'A' && node.href) {
                addItem(node.href, title);
                return;
              }
              const a = node.querySelector('a[href]');
              if (a && a.href) {
                addItem(a.href, title);
                return;
              }
              node = node.parentElement;
            }
          });

          // ── Méthode 3 : cibler directement les liens contenant "linkedin.com/in" ──
          document.querySelectorAll('a[href*="linkedin.com/in"]').forEach((a) => {
            const href  = a.href || '';
            // Cherche un h3 à l'intérieur ou à côté
            const h3    = a.querySelector('h3') || a.closest('div')?.querySelector('h3');
            const title = (h3?.innerText || h3?.textContent || a.innerText || '').trim();
            if (title.length > 5) addItem(href, title);
          });

          return items;
        });

        // Filtrer uniquement les profils LinkedIn
        const linkedIn = pageResults.filter((r) =>
          r.url && r.url.includes('linkedin.com/in/')
        );

        console.log(`      → ${pageResults.length} résultats totaux extraits`);
        console.log(`      → ${linkedIn.length} profils LinkedIn détectés`);
        if (linkedIn.length > 0) {
          linkedIn.forEach((r) => console.log(`         ✓ ${r.title.slice(0, 70)}`));
        } else if (pageResults.length > 0) {
          console.log('      ⚠️  Résultats trouvés mais aucun linkedin.com/in/ — exemples :');
          pageResults.slice(0, 3).forEach((r) => console.log(`         → ${r.url.slice(0, 80)}`));
        } else {
          console.log('      ❌  Aucun résultat extrait — vérifie debug_page.png');
        }
        results.push(...linkedIn);

        // Vérifier si Google a détecté un bot (CAPTCHA)
        const title = await page.title();
        const isCaptcha = title.toLowerCase().includes('captcha')
                       || title.toLowerCase().includes('unusual')
                       || title.toLowerCase().includes('avant de continuer')
                       || await page.$('form#captcha-form, #recaptcha, iframe[src*="recaptcha"]').then(el => !!el).catch(() => false);

        if (isCaptcha) {
          console.log('\n   🔒  CAPTCHA détecté !');
          console.log('   👉  Résous le CAPTCHA dans la fenêtre du navigateur...');
          console.log('   ⏳  Le script reprend automatiquement une fois terminé.\n');

          // Attendre que le CAPTCHA soit résolu (jusqu'à 5 minutes)
          // On détecte la résolution quand les résultats de recherche apparaissent
          try {
            await page.waitForSelector('h3, #search, #rso', { timeout: 300000 });
            await sleep(2000); // petite pause après résolution
            console.log('   ✅  CAPTCHA résolu, reprise du scraping...\n');
          } catch (_) {
            console.log('   ⏰  Timeout dépassé (5 min). Arrêt.');
            break;
          }
        }

        // Vérifier s'il y a une page suivante
        if (pageNum < maxPages - 1) {
          const hasNext = await page.evaluate(() => {
            return !!(
              document.querySelector('#pnnext') ||
              document.querySelector('a[aria-label="Page suivante"]') ||
              document.querySelector('a[id="pnnext"]')
            );
          });

          if (!hasNext) {
            console.log('   ⏹   Plus de pages disponibles.');
            break;
          }

          await randomDelay();
        }

      } catch (err) {
        console.log(`   ⚠️   Erreur page ${pageNum + 1} : ${err.message.slice(0, 100)}`);
      }
    }

  } catch (err) {
    console.error(`   ❌  Erreur Playwright : ${err.message}`);
    if (err.message.includes("Executable doesn't exist")) {
      console.error('\n   💡  Solution : exécutez  npx playwright install chromium  puis relancez.\n');
    }
  } finally {
    if (browser) await browser.close();
  }

  console.log(`\n   ✅  Total brut Playwright : ${results.length} profils collectés`);
  return results;
}

// ─────────────────────────────────────────────
// ÉTAPE 3 — ORCHESTRATEUR (API → Playwright)
// ─────────────────────────────────────────────

async function scrapeLinkedIn(company, city, country, maxPages) {
  // Essai API d'abord
  const apiResults = await searchViaCustomSearchAPI(company, city, country, maxPages);
  if (apiResults !== null) return apiResults;

  // Fallback Playwright
  return searchViaPlaywright(company, city, country, maxPages);
}

// ─────────────────────────────────────────────
// ÉTAPE 4 — NETTOYAGE DES PROFILS
// ─────────────────────────────────────────────

function cleanLinkedInResults(rawResults) {
  console.log('\n🧹  Nettoyage et déduplication...');

  const seenUrls  = new Set();
  const seenNames = new Set();
  const cleaned   = [];

  for (const r of rawResults) {
    if (!r.title || !r.url) continue;

    const normalizedUrl = r.url.split('?')[0].toLowerCase();
    if (seenUrls.has(normalizedUrl)) continue;
    seenUrls.add(normalizedUrl);

    const parsed = parseLinkedInTitle(r.title);
    if (!parsed) continue;

    const nameKey = parsed.name.toLowerCase().replace(/\s+/g, '');
    if (seenNames.has(nameKey)) continue;
    seenNames.add(nameKey);

    cleaned.push({
      name: parsed.name,
      role: parsed.role,
      url : r.url.split('?')[0],
    });
  }

  console.log(`   ✅  ${cleaned.length} profils valides (sur ${rawResults.length} bruts)`);
  return cleaned;
}

// ─────────────────────────────────────────────
// ÉTAPE 5 — PRÉDICTION DES EMAILS
// ─────────────────────────────────────────────

function predictEmailsForProfiles(profiles, publicEmails, siteUrl) {
  console.log('\n🔮  Prédiction des emails individuels...');

  // Détecter le domaine
  let domain = null;
  if (publicEmails.length > 0) {
    const domainsCount = {};
    publicEmails.forEach((e) => {
      const d = e.split('@')[1];
      if (d) domainsCount[d] = (domainsCount[d] || 0) + 1;
    });
    domain = Object.entries(domainsCount).sort((a, b) => b[1] - a[1])[0]?.[0];
  }
  if (!domain && siteUrl) {
    try { domain = new URL(siteUrl).hostname.replace(/^www\./, ''); } catch (_) {}
  }

  if (!domain) {
    console.log('   ⚠️   Domaine introuvable, prédiction impossible');
    return { patternInfo: null, predicted: [] };
  }

  const patternInfo     = detectDominantPattern(publicEmails) || { pattern: 'prenom.nom', domain };
  patternInfo.domain    = patternInfo.domain || domain;

  console.log(`   Domaine  : ${patternInfo.domain}`);
  console.log(`   Pattern  : ${patternInfo.pattern}`);

  const predicted = profiles
    .map((p) => ({ ...p, emailPredit: predictEmail(p.name, patternInfo) }))
    .filter((p) => p.emailPredit);

  console.log(`   ✅  ${predicted.length} email(s) prédit(s)`);
  return { patternInfo, predicted };
}

// ─────────────────────────────────────────────
// ÉTAPE 6 — RAPPORT TXT
// ─────────────────────────────────────────────

function generateReport({ company, city, country, profiles, emails, emailSources, patternInfo, predicted, siteUrl }) {
  const timestamp  = new Date().toLocaleString('fr-FR').replace(/[/:]/g, '-').replace(/\s/g, '_');
  const safeName   = company.replace(/[^a-zA-Z0-9\-_]/g, '_');
  const filename   = `rapport_${safeName}_${timestamp}.txt`;
  const outputPath = path.join(process.cwd(), filename);

  const L    = [];
  const sep  = '═══════════════════════════════════════════════════════════════';
  const sep2 = '───────────────────────────────────────────────────────────────';

  L.push(sep);
  L.push('  RAPPORT DE PROSPECTION RH');
  L.push(sep);
  L.push(`  Entreprise : ${company}`);
  if (city)    L.push(`  Ville      : ${city}`);
  L.push(`  Pays       : ${country}`);
  if (siteUrl) L.push(`  Site       : ${siteUrl}`);
  L.push(`  Date       : ${new Date().toLocaleString('fr-FR')}`);
  L.push(sep);
  L.push('');

  // Section 1 : profils LinkedIn
  L.push(sep2);
  L.push(`  SECTION 1 — PROFILS LINKEDIN  (${profiles.length} résultat(s))`);
  L.push(sep2);
  L.push('');

  if (profiles.length === 0) {
    L.push('  Aucun profil trouvé.');
    L.push('  → Conseils de dépannage :');
    L.push('    1. Vérifiez le screenshot debug_page1.png : CAPTCHA ? Page vide ?');
    L.push('    2. Configurez GOOGLE_API_KEY + GOOGLE_CX dans un fichier .env');
    L.push('    3. Relancez avec plus de pages : node scraper.js --company "..." --pages 5');
  } else {
    profiles.forEach((p, i) => {
      const pred = predicted.find((x) => x.url === p.url);
      L.push(`  [${String(i + 1).padStart(2, '0')}] ${p.name}`);
      L.push(`       Poste        : ${p.role}`);
      L.push(`       Profil       : ${p.url}`);
      if (pred?.emailPredit) L.push(`       Email prédit : ${pred.emailPredit}  ⚠️  à vérifier`);
      L.push('');
    });
  }

  // Section 2 : emails publics
  L.push(sep2);
  L.push(`  SECTION 2 — EMAILS PUBLICS TROUVÉS  (${emails.length} résultat(s))`);
  if (siteUrl) L.push(`  Site scanné : ${siteUrl}`);
  L.push(sep2);
  L.push('');

  if (emails.length === 0) {
    L.push('  Aucun email public trouvé sur le site.');
  } else {
    emails.forEach((e) => {
      L.push(`  • ${e}`);
      const src = emailSources.get(e);
      if (src) L.push(`    Source : ${src}`);
    });
  }
  L.push('');

  // Section 3 : pattern détecté
  L.push(sep2);
  L.push("  SECTION 3 — PATTERN D'EMAIL DÉTECTÉ");
  L.push(sep2);
  L.push('');

  if (!patternInfo) {
    L.push('  Aucun pattern détectable depuis les emails publics.');
    L.push('  → Pattern par défaut utilisé pour les prédictions : prenom.nom@domaine.com');
  } else {
    L.push(`  Domaine  : ${patternInfo.domain}`);
    L.push(`  Format   : ${patternInfo.pattern}  →  ex : ${predictEmail('Sophie Martin', patternInfo)}`);
    L.push('');
    L.push('  Basé sur les emails publics trouvés sur le site officiel.');
  }
  L.push('');

  // Section 4 : emails prédits
  L.push(sep2);
  L.push(`  SECTION 4 — EMAILS PRÉDITS  (${predicted.length} résultat(s))`);
  L.push(sep2);
  L.push('');
  L.push('  ⚠️  Ces emails sont PRÉDITS (non vérifiés). À valider avant utilisation.');
  L.push('');

  if (predicted.length === 0) {
    L.push('  Aucune prédiction possible (domaine ou pattern introuvable).');
  } else {
    predicted.forEach((p, i) => {
      L.push(`  [${String(i + 1).padStart(2, '0')}] ${p.name.padEnd(30)} ${p.emailPredit}`);
    });
  }

  L.push('');
  L.push(sep);
  L.push('  Fin du rapport');
  L.push(sep);

  fs.writeFileSync(outputPath, L.join('\n'), 'utf8');
  return outputPath;
}

// ─────────────────────────────────────────────
// MAIN
// ─────────────────────────────────────────────

async function main() {
  const args = parseArgs();

  if (!args.company) {
    console.error('\n❌  Usage : node scraper.js --company "Assystem" [--city Paris] [--country France] [--pages 3]\n');
    process.exit(1);
  }

  console.log('\n╔══════════════════════════════════════════════╗');
  console.log('║   LinkedIn & Email Scraper v2 — Prospection  ║');
  console.log('╚══════════════════════════════════════════════╝');
  console.log(`\n  Entreprise : ${args.company}`);
  if (args.city) console.log(`  Ville      : ${args.city}`);
  console.log(`  Pays       : ${args.country}`);
  console.log(`  Pages      : ${args.pages}`);

  const apiKey = process.env.GOOGLE_API_KEY;
  const cx     = process.env.GOOGLE_CX;
  if (apiKey && cx) {
    console.log('  Mode       : Google Custom Search API ✅');
  } else {
    console.log('  Mode       : Playwright (CAPTCHA possible — configurez .env pour l\'API)');
  }

  // 1. Site officiel
  const siteUrl = await findCompanyWebsite(args.company, args.country);

  // 2. Emails publics
  let emails = [], emailSources = new Map();
  if (siteUrl) {
    const emailData = await scanWebsiteForEmails(siteUrl);
    emails       = emailData.emails;
    emailSources = emailData.sources;
  }

  // 3. LinkedIn (API ou Playwright)
  const rawResults = await scrapeLinkedIn(args.company, args.city, args.country, args.pages);

  // 4. Nettoyage
  const profiles = cleanLinkedInResults(rawResults);

  // 5. Prédiction emails
  const { patternInfo, predicted } = predictEmailsForProfiles(profiles, emails, siteUrl);

  // 6. Rapport
  console.log('\n📝  Génération du rapport...');
  const outputPath = generateReport({
    company : args.company,
    city    : args.city,
    country : args.country,
    profiles, emails, emailSources, patternInfo, predicted, siteUrl,
  });

  console.log(`\n✅  Rapport généré : ${outputPath}`);
  console.log(`   → ${profiles.length} profil(s) LinkedIn`);
  console.log(`   → ${emails.length} email(s) public(s)`);
  console.log(`   → ${predicted.length} email(s) prédit(s)\n`);

  // Résumé console des profils trouvés
  if (profiles.length > 0) {
    console.log('─'.repeat(60));
    console.log('  PROFILS TROUVÉS :');
    console.log('─'.repeat(60));
    profiles.forEach((p, i) => {
      const pred = predicted.find((x) => x.url === p.url);
      console.log(`  ${String(i+1).padStart(2)}. ${p.name}`);
      console.log(`      ${p.role}`);
      if (pred?.emailPredit) console.log(`      📧  ${pred.emailPredit}`);
    });
    console.log('─'.repeat(60));
  }
}

main().catch((err) => {
  console.error('\n❌  Erreur fatale :', err.message);
  process.exit(1);
});