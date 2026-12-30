"""The Branfi Morning Times: genera PDF, latest.json e catalogo OPDS."""
import argparse, base64, calendar, hashlib, html, io, json, math, re, shutil, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import feedparser, requests, trafilatura, yaml
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageOps
from playwright.sync_api import sync_playwright
from pypdf import PdfReader, PdfWriter

UA = {"User-Agent": "Mozilla/5.0 (compatible; BranfiTimes/1.0; personal e-reader newspaper)"}
MESI = "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split()
GIORNI = "lunedì martedì mercoledì giovedì venerdì sabato domenica".split()
REPORT = []
E = html.escape

def log(msg):
    print(msg, flush=True)
    REPORT.append(msg)

def get(url, **kw):
    for tentativo in range(4):
        r = requests.get(url, headers=UA, timeout=25, **kw)
        if r.status_code != 429 or tentativo == 3:
            break
        attesa = r.headers.get("Retry-After", "")
        time.sleep(min(int(attesa) if attesa.isdigit() else 10 * (tentativo + 1), 60))
    r.raise_for_status()
    return r

def safe(label, fn, default):
    try:
        return fn()
    except Exception as exc:
        log(f"ERRORE {label}: {type(exc).__name__}: {str(exc)[:150]}")
        return default

def taglia(paragrafi, limite):
    out, n = [], 0
    for p in paragrafi:
        parole = len(p.split())
        if out and n + parole > limite:
            break
        out.append(p)
        n += parole
    return out

def img_uri(url, lato=420, grigio=True):
    im = Image.open(io.BytesIO(get(url).content))
    im.thumbnail((lato, lato))
    im = im.convert("RGBA")
    base = Image.new("RGBA", im.size, "white")
    base.alpha_composite(im)
    out = ImageOps.grayscale(base) if grigio else base.convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

# ---------- Notizie ----------
_TG = {}

def telegram(canale, dominio="ilpost.it", pagine=5):
    """Titoli e anteprime dalla pagina pubblica di un canale Telegram. Non visita il sito degli articoli."""
    if canale in _TG:
        return _TG[canale]
    voci, prima = {}, None
    for _ in range(pagine):
        zuppa = BeautifulSoup(get(f"https://t.me/s/{canale}", params={"before": prima} if prima else None).text, "lxml")
        messaggi = zuppa.select(".tgme_widget_message")
        if not messaggi:
            break
        for m in messaggi:
            ora = m.select_one("a.tgme_widget_message_date time")
            box = m.select_one("a.tgme_widget_message_link_preview")
            corpo = m.select_one(".tgme_widget_message_text")
            collegamenti = ([box] if box else []) + (corpo.find_all("a", href=True) if corpo else [])
            link = next((x.get("href", "") for x in collegamenti
                         if re.match(r"https?://", x.get("href", "")) and "t.me/" not in x.get("href", "")), "")
            link = link.split("?")[0]
            titolo = box.select_one(".link_preview_title") if box else None
            anteprima = box.select_one(".link_preview_description") if box else None
            if dominio == "ilpost.it":
                if not titolo or "ilpost.it/" not in link or any(x in link for x in ("/episodes/", "prime-pagine", "peanuts")):
                    continue
                titolo = titolo.get_text(" ", strip=True)
            else:
                righe = corpo.get_text("\n", strip=True).split("\n") if corpo else []
                titolo = titolo.get_text(" ", strip=True) if titolo else next((r for r in righe if len(r) > 15), "")
            if not ora or not link or not titolo:
                continue
            voci[link] = {"title": titolo, "link": link,
                          "summary": anteprima.get_text(" ", strip=True) if anteprima else (corpo.get_text(" ", strip=True) if corpo else ""),
                          "published_parsed": datetime.fromisoformat(ora["datetime"]).utctimetuple()}
        numero = messaggi[0].get("data-post", "/").split("/")[-1]
        if not numero.isdigit():
            break
        prima = numero
    _TG[canale] = sorted(voci.values(), key=lambda v: v["published_parsed"], reverse=True)
    return _TG[canale]

def dal_post(cfg, visti):
    """Riquadro con titolo e anteprima delle ultime notizie, per quelle non già nel giornale."""
    vietate = cfg["filtro_politica"] + cfg["filtro_gossip"]
    righe = []
    for v in telegram(cfg["canale_post"]):
        if time.time() - calendar.timegm(v["published_parsed"]) > 24 * 3600 or v["link"] in visti:
            continue
        if any(k in f"{v['title']} {v['link']}".lower() for k in vietate):
            continue
        anteprima = [v["summary"]]
        firma = impronta(v["title"], anteprima)
        if any(k in visti for k in chiavi(v["title"], anteprima)) or any(stessa(firma, x) for x in _pubblicate):
            continue
        _pubblicate.append(firma)
        visti.add(v["link"])
        visti.update(chiavi(v["title"], anteprima))
        righe.append(f"<h3>{E(v['title'])}</h3><p>{E(v['summary'])}</p>")
        if len(righe) == cfg.get("notizie_post", 8):
            break
    log(f"DAL POST: {len(righe)} notizie")
    return "<article>" + "".join(righe) + "</article>" if righe else ""

def leggi_feed(fonte):
    if fonte.get("riserva"):
        voci = leggi_feed({k: v for k, v in fonte.items() if k != "riserva"})
        if not voci:
            voci = safe(fonte["nome"] + " (pagina)", lambda: pagina_notizie({**fonte, "pagina": fonte["riserva"]}), [])
            log(f"FEED {fonte['nome']} dalla pagina: {len(voci)} voci")
        return voci
    if fonte.get("telegram"):
        voci = safe(fonte["nome"] + " (Telegram)", lambda: telegram(fonte["telegram"], fonte.get("dominio", "ilpost.it")), [])
        log(f"FEED {fonte['nome']}: {len(voci)} voci")
        return voci
    if fonte.get("pagina"):
        voci = safe(fonte["nome"] + " (pagina)", lambda: pagina_notizie(fonte), [])
        log(f"FEED {fonte['nome']}: {len(voci)} voci")
        return voci
    voci = safe(fonte["nome"] + " (feed)", lambda: feedparser.parse(get(fonte["feed"]).content).entries, [])
    if not voci and fonte.get("sito"):
        def scopri():
            zuppa = BeautifulSoup(get(fonte["sito"]).text, "lxml")
            for link in zuppa.find_all("link", type=re.compile("(rss|atom)\\+xml")):
                trovate = feedparser.parse(get(urljoin(fonte["sito"], link["href"])).content).entries
                if trovate:
                    return trovate
            return []
        voci = safe(fonte["nome"] + " (ricerca feed)", scopri, [])
    log(f"FEED {fonte['nome']}: {len(voci)} voci")
    return voci

_robots = {}

def consentito(url):
    """Rispetta il robots.txt del sito. Se manca si può leggere; se il sito lo nega, no."""
    base = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if base not in _robots:
        rp = RobotFileParser()
        try:
            r = requests.get(base + "/robots.txt", headers=UA, timeout=20)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
            elif r.status_code in (401, 403) or r.status_code >= 500:
                rp.disallow_all = True
            else:
                rp.allow_all = True
        except Exception:
            rp.disallow_all = True
        rp.modified()
        _robots[base] = rp
    return _robots[base].can_fetch("BranfiTimes", url)

A_PAGAMENTO = r'"isAccessibleForFree"\s*:\s*"?false|subscription required|riservato agli abbonati|contenuto per (gli )?abbonati'

def testo(url):
    """Restituisce (paragrafi, immagine, data). paragrafi è None se l'articolo è a pagamento."""
    if not consentito(url):
        log(f"  il sito non consente la lettura automatica: {url}")
        return [], None, None
    pagina = get(url).text
    t = trafilatura.extract(pagina, include_comments=False, include_tables=False, favor_precision=True) or ""
    if len(t.split()) < 150 and re.search(A_PAGAMENTO, pagina, re.I):
        return None, None, None
    meta = trafilatura.extract_metadata(pagina)
    return ([p.strip() for p in t.split("\n") if len(p.strip()) > 40],
            meta.image if meta else None, meta.date if meta else None)

def pagina_notizie(fonte):
    """Per le testate senza feed: raccoglie i titoli dalla pagina delle notizie."""
    url = fonte["pagina"]
    if not consentito(url):
        log(f"FEED {fonte['nome']}: il sito non consente la lettura automatica")
        return []
    zuppa = BeautifulSoup(get(url).text, "lxml")
    voci, host = {}, urlparse(url).netloc
    for x in zuppa.find_all("a", href=True):
        link = urljoin(url, x["href"]).split("#")[0].split("?")[0]
        h = x.find(["h1", "h2", "h3", "h4"])
        titolo = (h or x).get_text(" ", strip=True)
        if "Read More" in titolo:
            continue
        p = urlparse(link)
        ultimo = p.path.rstrip("/").split("/")[-1]
        if p.netloc != host or len(titolo) < 30 or ultimo.count("-") < 3 or fonte.get("percorso", "") not in p.path:
            continue
        voci.setdefault(link, {"title": titolo, "link": link, "da_pagina": True})
    return list(voci.values())[:25]

STOP = set("della delle dello degli dalla nella nelle dopo sono come anche alla alle agli sulla sulle contro ancora perche oggi anni nuovo nuova ecco video foto after with from that this have over says will into about their more".split())

def radici(titolo):
    return {w[:5] for w in re.findall(r"\w{4,}", titolo.lower()) if w not in STOP}

def simili(a, b):
    comuni = len(a & b)
    return comuni >= 3 or (comuni >= 2 and comuni / max(1, min(len(a), len(b))) >= 0.4)

def riassunto(v):
    grezzo = v["content"][0]["value"] if v.get("content") else v.get("summary", "")
    zuppa = BeautifulSoup(grezzo, "lxml")
    # Si va a capo solo sui blocchi: link e grassetti restano dentro la frase.
    for x in zuppa.find_all(["p", "br", "div", "li", "h1", "h2", "h3", "h4", "blockquote", "figcaption"]):
        x.append("\n")
    righe = [" ".join(r.split()) for r in zuppa.get_text().split("\n")]
    return [r for r in righe if len(r) > 40]

_pubblicate = []

def impronta(titolo, paragrafi):
    parole = " ".join(paragrafi).split()[:160]
    return radici(titolo), radici(" ".join(parole))

def stessa(a, b):
    """Stessa notizia: titoli simili, oppure testi che parlano delle stesse cose."""
    if simili(a[0], b[0]):
        return True
    comuni = len(a[1] & b[1]) / max(1, min(len(a[1]), len(b[1])))
    return comuni >= 0.35 or (comuni >= 0.18 and len(a[0] & b[0]) >= 2)

def chiavi(titolo, paragrafi):
    """Riconoscono un articolo identico nei giorni successivi, anche se cambia il link."""
    out = ["t:" + re.sub(r"\W+", "", titolo.lower())]
    corpo = re.sub(r"\W+", "", " ".join(paragrafi).lower())[:300]
    if len(corpo) >= 150:
        out.append("c:" + hashlib.sha1(corpo.encode()).hexdigest()[:16])
    return out

INUTILI = re.compile(r"(listen to (this |the )?(article|story)|ascolta (l'articolo|la notizia|questo articolo)|"
                     r"\b\d+\s*min(ute)?s? (read|listen|di lettura)\b|tempo di lettura:?\s*\d+\s*min\w*)[\s:.|\-–]*", re.I)

def pulisci(paragrafi):
    return [q for q in (INUTILI.sub("", p).strip() for p in paragrafi) if len(q) > 25]

def giorno_mese(data):
    d = datetime.strptime(data[:10], "%Y-%m-%d")
    return f"{d.day} {MESI[d.month-1]}"

def pertinente(sez, titolo, link, paragrafi):
    """Controlla di che luogo parla l'articolo, non chi lo pubblica."""
    if not sez.get("luoghi"):
        return True
    cerca = lambda parole, t: len(re.findall(r"\b(?:" + "|".join(parole) + r")", t, re.I)) if parole else 0
    if cerca(sez.get("escludi_titolo"), titolo) or any(x in link for x in sez.get("escludi_link", [])):
        return False
    if paragrafi and cerca(sez.get("escludi_inizio"), paragrafi[0][:100]):
        return False
    return cerca(sez["luoghi"], titolo) > 0 or cerca(sez["luoghi"], " ".join(paragrafi)) >= 2

def sezione(sez, cfg, visti):
    ore = sez.get("ore", 36)
    politica = cfg["filtro_politica"] if sez.get("senza_politica") else []
    gossip = cfg["filtro_gossip"] if sez.get("senza_gossip") else []
    code, tutte = [], []
    for fonte in sez["fonti"]:
        lista = []
        for posto, v in enumerate(leggi_feed(fonte)[:60]):
            link, titolo = v.get("link"), BeautifulSoup(v.get("title", ""), "lxml").get_text().strip()
            quando = v.get("published_parsed") or v.get("updated_parsed")
            if not link or not titolo or link in visti:
                continue
            if quando and time.time() - calendar.timegm(quando) > fonte.get("ore", ore) * 3600:
                continue
            if re.search(r"\bVIDEO\b|^Video\s*[|:]", titolo) or "/video/" in link:
                continue
            if titolo.startswith("[$]") or chiavi(titolo, [])[0] in visti:
                continue
            tutto = f"{titolo} {link}".lower()
            if any(k in tutto for k in gossip):
                continue
            giorno_voce = datetime.fromtimestamp(calendar.timegm(quando), ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d") if quando else None
            lista.append({"data": giorno_voce, "titolo": titolo, "link": link, "fonte": fonte["nome"], "posto": posto, "radici": radici(titolo),
                          "riassunto": riassunto(v), "solo_titolo": bool(fonte.get("telegram")) and not fonte.get("dominio"),
                          "da_pagina": v.get("da_pagina", False), "politica": any(k in tutto for k in politica)})
        code.append(lista)
        tutte += lista
    # Importanza = quante testate diverse ne parlano, poi quanto è in alto nel feed.
    for c in tutte:
        c["testate"] = len({d["fonte"] for d in tutte if d is c or simili(c["radici"], d["radici"])})
    minimo = cfg.get("testate_per_politica", 3)
    ammessa = lambda c: not c["politica"] or c["testate"] >= minimo
    if sez.get("per_importanza"):
        ordine = sorted(filter(ammessa, tutte), key=lambda c: (-c["testate"], c["posto"]))
    else:
        if code and not sez.get("preferita"):
            giro = datetime.now(ZoneInfo("Europe/Rome")).toordinal() % len(code)
            code = code[giro:] + code[:giro]
        # Un articolo per fonte a turno, così nessuna testata domina.
        ordine = []
        for i in range(max(map(len, code), default=0)):
            for l in code:
                quanti = 2 if l and l[0]["fonte"] == sez.get("preferita") else 1
                ordine += [x for x in l[i*quanti:(i+1)*quanti] if ammessa(x)]
    garantita = sez.get("garantita")
    if garantita:
        prima = next((c for c in tutte if c["fonte"] == garantita), None)
        ordine = ([prima] if prima else []) + [c for c in ordine if c["fonte"] != garantita]
    if sez.get("prima"):
        in_cima = [c for c in tutte if not c["solo_titolo"]
                   and re.search(sez["prima"], c["titolo"] + " " + " ".join(c["riassunto"]), re.I)]
        ordine = in_cima + [c for c in ordine if c not in in_cima]
    scelti, per_fonte, per_luogo = [], {}, {}

    def prepara(c):
        paragrafi, immagine, data = safe(c["link"], lambda: testo(c["link"]), ([], None, None))
        if paragrafi is None:
            log(f"  SCARTATO (a pagamento) {c['fonte']}: {c['titolo']}")
            return None
        if c["da_pagina"]:
            limite = (datetime.now(ZoneInfo("Europe/Rome")) - timedelta(hours=ore)).strftime("%Y-%m-%d")
            if not data or data < limite:
                log(f"  SCARTATO (vecchio o senza data) {c['fonte']}: {c['titolo']}")
                return None
        paragrafi = pulisci(paragrafi)
        completo = sum(len(p.split()) for p in paragrafi) >= 80
        if not completo:
            paragrafi = pulisci(c["riassunto"])
        if sum(len(p.split()) for p in paragrafi) < 30:
            log(f"  SCARTATO (testo non leggibile) {c['fonte']}: {c['link']}")
            return None
        if not pertinente(sez, c["titolo"], c["link"], paragrafi):
            log(f"  SCARTATO (altro luogo) {c['fonte']}: {c['titolo']}")
            return None
        if any(k in visti for k in chiavi(c["titolo"], paragrafi)):
            log(f"  SCARTATO (già uscito) {c['fonte']}: {c['titolo']}")
            return None
        return {"c": c, "data": c["data"] or data, "paragrafi": paragrafi, "immagine": immagine, "completo": completo,
                "impronta": impronta(c["titolo"], paragrafi)}

    for c in ordine:
        if len(scelti) >= sez["articoli"]:
            break
        if c["solo_titolo"] or c["link"] in visti or any(simili(c["radici"], x[0]) for x in _pubblicate):
            continue
        if per_fonte.get(c["fonte"], 0) >= sez.get("max_per_fonte", 99):
            continue
        p = prepara(c)
        if not p:
            continue
        if any(stessa(p["impronta"], x) or (sez.get("locale") and len((p["impronta"][0] & x[0]) - {"paler", "manto"}) >= 2)
               for x in _pubblicate):
            log(f"  SCARTATO (doppione) {c['fonte']}: {c['titolo']}")
            continue
        if not p["completo"]:  # c'è la stessa notizia altrove col testo intero?
            gemelli = [d for d in tutte if d["fonte"] != c["fonte"] and not d["solo_titolo"] and d["link"] not in visti and len(d["radici"] & c["radici"]) >= 2]
            for d in gemelli[:3]:
                q = prepara(d)
                if q and q["completo"] and stessa(p["impronta"], q["impronta"]):
                    p, c = q, d
                    break
        if sez.get("max_per_luogo"):
            trovato = re.search(r"\b(?:" + "|".join(sez["luoghi"]) + r")", c["titolo"] + " " + " ".join(p["paragrafi"]), re.I)
            luogo = trovato.group(0).lower() if trovato else ""
            if per_luogo.get(luogo, 0) >= sez["max_per_luogo"]:
                continue
            per_luogo[luogo] = per_luogo.get(luogo, 0) + 1
        temi = [t for t in sez.get("temi", []) if re.search(r"\b(?:" + t + ")", c["titolo"], re.I)]
        if any(per_luogo.get("tema " + t, 0) >= 2 for t in temi):
            log(f"  SCARTATO (già 2 sullo stesso paese) {c['fonte']}: {c['titolo']}")
            continue
        for t in temi:
            per_luogo["tema " + t] = per_luogo.get("tema " + t, 0) + 1
        per_fonte[c["fonte"]] = per_fonte.get(c["fonte"], 0) + 1
        brevi = taglia(p["paragrafi"], cfg["parole_per_articolo"])
        art = {"titolo": c["titolo"], "link": c["link"], "fonte": c["fonte"], "testo": brevi,
               "tagliato": len(brevi) < len(p["paragrafi"]), "foto": None}
        if p["data"] and p["data"][:10] != datetime.now(ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d"):
            art["data"] = giorno_mese(p["data"])
        if p["immagine"] and not scelti:
            art["foto"] = safe("foto", lambda: img_uri(p["immagine"]), None)
        scelti.append(art)
        _pubblicate.append(p["impronta"])
        visti.add(c["link"])
        visti.update(chiavi(c["titolo"], p["paragrafi"]))
        log(f"  [{c['testate']} testate] {c['fonte']}: {c['titolo']}")
    log(f"  candidati dopo i filtri: {len(tutte)}")
    log(f"SEZIONE {sez['titolo']}: {len(scelti)} articoli su {sez['articoli']}")
    return scelti

# ---------- Geografia e accadde oggi (Wikipedia / Wikidata) ----------
def wiki(titolo, lingua="it"):
    """Cerca la voce e ne restituisce titolo, introduzione e miniatura."""
    q = {"action": "query", "format": "json", "generator": "search", "gsrsearch": titolo, "gsrlimit": 1,
         "prop": "extracts|pageimages|coordinates|pageprops", "ppprop": "wikibase_item", "exintro": 1, "explaintext": 1, "pithumbsize": 500}
    pagine = get(f"https://{lingua}.wikipedia.org/w/api.php", params=q).json()["query"]["pages"]
    p = next(iter(pagine.values()))
    par = [x for x in p.get("extract", "").split("\n") if len(x) > 30]
    punto = p.get("coordinates")
    return {"titolo": p["title"], "testo": par, "foto": p.get("thumbnail", {}).get("source"),
            "qid": p.get("pageprops", {}).get("wikibase_item"),
            "punto": (punto[0]["lat"], punto[0]["lon"]) if punto else None}

def rubrica(nome, elenco, giorno, controllo=None):
    for salto in range(4):
        voce = elenco[(giorno + salto) % len(elenco)]
        r = safe(f"{nome}: {voce}", lambda: wiki(voce), None)
        if r and r["testo"] and (not controllo or controllo in r["titolo"].lower()):
            foto = r["foto"]
            art = {"rubrica": nome, "titolo": r["titolo"], "testo": taglia(r["testo"], 170),
                   "foto": safe("foto " + voce, lambda: img_uri(foto), None) if foto else None}
            safe("arricchimento " + voce, lambda: arricchisci(art, r, controllo == "aeroport"), None)
            return art
    return None

def pagina_del_giorno(oggi):
    titolo = f"{oggi.day}º {MESI[oggi.month-1]}" if oggi.day == 1 else f"{oggi.day} {MESI[oggi.month-1]}"
    q = {"action": "parse", "page": titolo, "prop": "text", "format": "json", "redirects": 1}
    zuppa = BeautifulSoup(get("https://it.wikipedia.org/w/api.php", params=q).json()["parse"]["text"]["*"], "lxml")
    for x in zuppa.select("sup, .mw-editsection, style"):
        x.decompose()
    sezioni, corrente = {}, None
    for el in zuppa.find_all(["h2", "h3", "li"]):
        if el.name == "h2":
            corrente = el.get_text(" ", strip=True)
        elif el.name == "li" and corrente:
            sezioni.setdefault(corrente, []).append(el)
    return sezioni

def pulito(el):
    return re.sub(r"\s+([,.;:)])", r"\1", " ".join(el.get_text(" ").split()))

def feste(sezioni):
    voci = sezioni.get("Feste e ricorrenze", [])
    nazionali = [li for li in voci if li.find_parent("li") and pulito(li.find_parent("li")).startswith("Nazional")]
    out = []
    for li in nazionali[:4]:
        link = [a for a in li.find_all("a") if a.get("title")]
        perche = []
        if len(link) > 1:
            r = safe("festa", lambda: wiki(link[-1]["title"]), None)
            perche = taglia(r["testo"], 70) if r else []
        out.append((pulito(li), perche))
    return out

def accadde(sezioni, quanti=7):
    voci = [pulito(li) for li in sezioni.get("Eventi", []) if not li.find("ul")]
    if len(voci) <= quanti:
        return voci
    passo = len(voci) / quanti
    return [voci[int(i * passo + passo / 2)] for i in range(quanti)]

def pagina_nati(oggi):
    giorno = f"{oggi.day}º" if oggi.day == 1 else str(oggi.day)
    q = {"action": "parse", "page": f"Nati il {giorno} {MESI[oggi.month-1]}", "prop": "text", "format": "json", "redirects": 1}
    zuppa = BeautifulSoup(get("https://it.wikipedia.org/w/api.php", params=q).json()["parse"]["text"]["*"], "lxml")
    for x in zuppa.select("sup, style"):
        x.decompose()
    return zuppa.find_all("li")

def a_blocchi(x, n=50):
    for i in range(0, len(x), n):
        yield x[i:i + n]

def compleanni(oggi, totale=15, italiani=5, classifica=True):
    """Persone in vita nate oggi, dalle più note (voci in più lingue) con almeno `italiani` italiani."""
    persone = {}
    for li in pagina_nati(oggi):
        testo_li = pulito(li)
        m = re.match(r"(\d{4})\s*[-–—]\s*(.+)", testo_li)
        padre = li.find_parent("li")
        anno_padre = re.match(r"\s*(\d{4})", pulito(padre)) if padre else None
        if m:
            anno, resto = int(m.group(1)), m.group(2)
        elif anno_padre:
            anno, resto = int(anno_padre.group(1)), testo_li
        else:
            continue
        link = next((a["title"] for a in li.find_all("a") if a.get("title") and not re.match(r"Nati n|\d", a["title"])
                     and "non esiste" not in a["title"] and a.get_text(strip=True) and a.get_text(strip=True) in testo_li), None)
        if not link or "†" in testo_li or oggi.year - anno > 105 or "," not in resto:
            continue
        nome, ruolo = resto.split(",", 1)
        persone[link] = {"nome": nome.strip(), "eta": oggi.year - anno, "ruolo": ruolo.strip(" ;."),
                         "italiano": bool(re.search(r"\bitalian[oaie]\b", ruolo))}
    log(f"COMPLEANNI: {len(persone)} candidati")
    def riga(p):
        return f"{p['nome']}, {p['eta']} anni, {p['ruolo']}"
    if not classifica:  # piano di riserva: nomi presi dall'elenco, senza ordine di notorietà
        it = [p for p in persone.values() if p["italiano"]]
        al = [p for p in persone.values() if not p["italiano"]]
        sparsi = lambda x, n: x[::max(1, len(x) // max(1, n))][:n]
        scelti = sparsi(it, italiani)
        return [riga(p) for p in scelti + sparsi(al, totale - len(scelti))]
    qid = {}
    for gruppo in a_blocchi(list(persone)):
        q = {"action": "query", "format": "json", "titles": "|".join(gruppo), "prop": "pageprops",
             "ppprop": "wikibase_item", "redirects": 1}
        r = get("https://it.wikipedia.org/w/api.php", params=q).json()["query"]
        indietro = {x["to"]: x["from"] for x in r.get("normalized", []) + r.get("redirects", [])}
        for p in r["pages"].values():
            titolo = indietro.get(p["title"], p["title"])
            if titolo in persone and "pageprops" in p:
                qid[p["pageprops"]["wikibase_item"]] = titolo
        time.sleep(1)

    def wikidata(ids, props):
        q = {"action": "wbgetentities", "ids": "|".join(ids), "props": props, "format": "json"}
        return get("https://www.wikidata.org/w/api.php", params=q).json()["entities"]

    for gruppo in a_blocchi(list(qid)):
        for i, ent in wikidata(gruppo, "sitelinks").items():
            persone[qid[i]]["fama"] = len(ent.get("sitelinks", {}))
            persone[qid[i]]["qid"] = i
        time.sleep(1)
    ordinati = sorted((p for p in persone.values() if "qid" in p), key=lambda p: -p["fama"])
    # Secondo controllo sui più noti: scarta chi su Wikidata ha una data di morte.
    finalisti = [p for p in ordinati if p["italiano"]][:12] + [p for p in ordinati if not p["italiano"]][:30]
    for gruppo in a_blocchi([p["qid"] for p in finalisti]):
        for i, ent in wikidata(gruppo, "claims").items():
            if ent.get("claims", {}).get("P570"):
                persone[qid[i]]["morto"] = True
    vivi = [p for p in finalisti if not p.get("morto")]
    scelti = sorted([p for p in vivi if p["italiano"]], key=lambda p: -p["fama"])[:italiani]
    altri = sorted((p for p in vivi if p not in scelti), key=lambda p: -p["fama"])
    scelti += altri[:totale - len(scelti)]
    log(f"COMPLEANNI: {len(scelti)} scelti, {sum(p['italiano'] for p in scelti)} italiani")
    return [riga(p) for p in sorted(scelti, key=lambda p: -p["fama"])]

def bandiere(oggi):
    q = f"""SELECT DISTINCT ?fLabel ?d WHERE {{ ?f wdt:P31/wdt:P279* wd:Q14660; p:P571/psv:P571 ?v.
      ?v wikibase:timeValue ?d; wikibase:timePrecision 11. FILTER(MONTH(?d)={oggi.month} && DAY(?d)={oggi.day})
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }} }} LIMIT 6"""
    righe = get("https://query.wikidata.org/sparql", params={"query": q, "format": "json"}).json()["results"]["bindings"]
    return [f"{r['fLabel']['value']}: adottata nel {r['d']['value'][:4]}" for r in righe]

def quiz(elenco, giorno):
    nome, file, punto = elenco[giorno % len(elenco)]
    url = f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(file + '.svg')}?width=500"
    return {"nome": nome, "foto": img_uri(url, 500), "mappa": safe("mappa bandiera", lambda: mappamondo(*punto), "")}

# ---------- Mappe e scheda aeroporto ----------
TERRE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_50m_land.geojson"
_terre = []

def mappamondo(lat, lon, lato=400):
    """Globo centrato sul luogo, disegnato dai dati Natural Earth (pubblico dominio)."""
    if not _terre:
        piana = Image.new("L", (2880, 1440), 255)
        penna = ImageDraw.Draw(piana)
        for f in get(TERRE).json()["features"]:
            g = f["geometry"]
            for pol in ([g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]):
                penna.polygon([((x + 180) * 8, (90 - y) * 8) for x, y, *_ in pol[0]], fill=150, outline=60)
        _terre.append(piana)
    piana = _terre[0].load()
    out = Image.new("L", (lato, lato), 255)
    px, raggio = out.load(), lato / 2 - 3
    f0, l0 = math.radians(lat), math.radians(lon)
    for j in range(lato):
        for i in range(lato):
            x, y = (i - lato / 2) / raggio, (lato / 2 - j) / raggio
            r2 = x * x + y * y
            if r2 > 1:
                continue
            z = math.sqrt(1 - r2)
            f = math.asin(max(-1, min(1, z * math.sin(f0) + y * math.cos(f0))))
            l = l0 + math.atan2(x, z * math.cos(f0) - y * math.sin(f0))
            gradi = (math.degrees(l) + 180) % 360
            px[i, j] = piana[min(2879, int(gradi * 8)), min(1439, int((90 - math.degrees(f)) * 8))]
    penna = ImageDraw.Draw(out)
    c = lato / 2
    penna.ellipse([3, 3, lato - 3, lato - 3], outline=0, width=2)
    penna.ellipse([c - 20, c - 20, c + 20, c + 20], outline=255, width=9)
    penna.ellipse([c - 18, c - 18, c + 18, c + 18], outline=0, width=5)
    penna.ellipse([c - 5, c - 5, c + 5, c + 5], fill=0, outline=255)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return f'<img class="globo" src="data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}">'

def entita(qid):
    q = {"action": "wbgetentities", "ids": qid, "props": "claims|sitelinks", "format": "json"}
    return get("https://www.wikidata.org/w/api.php", params=q).json()["entities"][qid]

def valori(ent, prop):
    return [c for c in ent.get("claims", {}).get(prop, []) if c.get("rank") != "deprecated" and "datavalue" in c["mainsnak"]]

def destinazioni(lingua, titolo, quante=3):
    q = {"action": "parse", "page": titolo, "prop": "text", "format": "json", "redirects": 1}
    zuppa = BeautifulSoup(get(f"https://{lingua}.wikipedia.org/w/api.php", params=q).json()["parse"]["text"]["*"], "lxml")
    for x in zuppa.select("sup, style"):
        x.decompose()
    for h in zuppa.find_all(["h2", "h3"]):
        if not re.search("destinazioni|destinations", h.get_text(), re.I):
            continue
        tabella = h.find_next("table")
        if not tabella:
            continue
        mete = []
        for riga in tabella.find_all("tr")[1:]:
            celle = riga.find_all(["td", "th"])
            if len(celle) >= 2:
                for a in celle[1].find_all("a"):
                    nome = a.get_text(" ", strip=True)
                    if len(nome) > 2 and nome not in mete and not re.match("(?i)(stagional|seasonal|charter|cargo)", nome):
                        mete.append(nome)
        if mete:
            return mete[:quante]
    return []

def scheda_aeroporto(ent, titolo_it):
    testo_di = lambda p: next((c["mainsnak"]["datavalue"]["value"] for c in valori(ent, p)), "")
    passeggeri = []
    for c in valori(ent, "P3872"):
        quando = c.get("qualifiers", {}).get("P585")
        if quando and "datavalue" in quando[0]:
            anno = quando[0]["datavalue"]["value"]["time"][1:5]
            passeggeri.append((anno, int(float(c["mainsnak"]["datavalue"]["value"]["amount"]))))
    traffico = ""
    if passeggeri:
        anno, n = max(passeggeri)
        traffico = f"{n:,}".replace(",", ".") + f" ({anno})"
    mete = safe("destinazioni it", lambda: destinazioni("it", titolo_it), [])
    inglese = ent.get("sitelinks", {}).get("enwiki", {}).get("title")
    if not mete and inglese:
        mete = safe("destinazioni en", lambda: destinazioni("en", inglese), [])
    righe = [("IATA", testo_di("P238")), ("ICAO", testo_di("P239")), ("Passeggeri annui", traffico),
             ("Collegamenti", ", ".join(mete))]
    return '<div class="scheda">' + "".join(f"<p><b>{a}:</b> {E(str(b))}</p>" for a, b in righe if b) + "</div>"

def arricchisci(r, voce_wiki, aeroporto):
    """Aggiunge mappa (e scheda, per gli aeroporti). Se qualcosa manca, l'articolo resta."""
    ent = safe("wikidata", lambda: entita(voce_wiki["qid"]), {}) if voce_wiki.get("qid") else {}
    punto = voce_wiki.get("punto")
    if not punto and valori(ent, "P625"):
        v = valori(ent, "P625")[0]["mainsnak"]["datavalue"]["value"]
        punto = (v["latitude"], v["longitude"])
    r["mappa"] = safe("mappa " + r["titolo"], lambda: mappamondo(*punto), "") if punto else ""
    if aeroporto and ent:
        r["scheda"] = safe("scheda aeroporto", lambda: scheda_aeroporto(ent, voce_wiki["titolo"]), "")
    log(f"ATLANTE {r['titolo']}: mappa {'sì' if r['mappa'] else 'no'}, scheda {'sì' if r.get('scheda') else 'no'}")

# ---------- Motto dai film ----------
def frase_del_giorno(frasi, storico, giorno):
    """Una frase diversa ogni giorno; quelle usate restano segnate nello storico."""
    chiave = lambda f: "f:" + hashlib.sha1(f[0].encode()).hexdigest()[:12]
    di_oggi = [f for f in frasi if storico.get(chiave(f)) == giorno]
    nuove = sorted((f for f in frasi if chiave(f) not in storico), key=chiave)
    if di_oggi:
        scelta = di_oggi[0]
    elif nuove:
        scelta = nuove[0]
    else:
        log("FRASI ESAURITE: aggiungerne di nuove in config.yaml")
        scelta = min(frasi, key=lambda f: storico.get(chiave(f), 0))
    storico[chiave(scelta)] = giorno
    log(f"FRASI ancora da usare: {max(0, len(nuove) - (0 if di_oggi else 1))}")
    return f"“{scelta[0]}” — {scelta[1]} ({scelta[2]})"

# ---------- Impaginazione ----------
def articolo(a):
    foto = f'<img src="{a["foto"]}">' if a.get("foto") else ""
    corpo = "".join(f"<p>{E(p)}</p>" for p in a["testo"])
    nota = " · estratto" if a.get("tagliato") else ""
    fonte = f'<div class="fonte">{E(a["fonte"])}{nota}</div>' if a.get("fonte") else ""
    occhio = f'<div class="occhio">{E(a["rubrica"])}</div>' if a.get("rubrica") else ""
    classe = ""
    if a.get("mappa"):  # rubriche col globo: tutta larghezza, foto e mappa affiancate
        classe = ' class="largo"'
        foto = f'<div class="coppia">{foto}{a["mappa"]}</div>'
    data = f'<div class="quando">{E(a["data"])}</div>' if a.get("data") else ""
    if a.get("nuova"):
        classe = ' class="largo nuova"'
    return f'<article{classe}>{occhio}<h3>{E(a["titolo"])}</h3>{fonte}{data}{a.get("scheda", "")}{foto}{corpo}</article>'

def elenco(titolo, righe):
    if not righe:
        return ""
    return f'<article><div class="occhio">{E(titolo)}</div><ul>' + "".join(f"<li>{E(r)}</li>" for r in righe) + "</ul></article>"

def font_css():
    cartella = Path(__file__).parent / "assets" / "fonts"
    if not (cartella / "fonts.css").exists():
        return ""
    def sost(m):
        f = cartella / m.group(1).strip("'\"")
        return f"url(data:font/woff2;base64,{base64.b64encode(f.read_bytes()).decode()})" if f.exists() else m.group(0)
    return re.sub(r"url\(([^)]+\.woff2['\"]?)\)", sost, (cartella / "fonts.css").read_text())

def componi(cfg, data_lunga, notizie, atlante, oggi_storia, soluzione, post=""):
    pg = cfg["pagina"]
    css = f"""{font_css()}
    body{{margin:0;font:{pg['corpo_pt']}pt/1.28 'Newsreader',Georgia,serif;color:#000}}
    header{{text-align:center;border-bottom:2pt double #000;margin-bottom:2mm}}
    h1{{font:19pt/1.1 'UnifrakturMaguntia',serif;margin:0}} .data{{font-size:6.5pt;padding:.8mm 0}}
    .cols{{column-fill:auto;column-count:{pg['colonne']};column-gap:3mm;column-rule:.3pt solid #777}}
    .banner{{column-span:all;break-before:page;border-top:1.5pt solid #000;border-bottom:.5pt solid #000;
      font:800 10pt 'Libre Franklin',Arial,sans-serif;text-transform:uppercase;margin:0 0 2mm;padding:.8mm 0}}
    h3{{font:700 9.2pt/1.12 'Playfair Display',Georgia,serif;margin:0 0 .8mm;break-after:avoid}}
    article{{margin-bottom:3mm}} p{{margin:0 0 1mm;text-align:justify;hyphens:auto;orphans:2;widows:2}}
    .fonte,.occhio{{font:700 5.8pt 'Libre Franklin',Arial,sans-serif;text-transform:uppercase;margin-bottom:1mm;break-after:avoid}}
    .occhio{{border-bottom:.5pt solid #000}} img{{width:100%;margin-bottom:1mm}}
    .largo{{column-span:all}} .nuova{{break-before:page}} .quando{{font-size:6.2pt;font-style:italic;margin-bottom:1mm}} .motto{{font-style:italic;font-size:6.6pt;padding:0 1mm .8mm}} .coppia{{display:flex;gap:2mm;align-items:center;justify-content:center;break-inside:avoid;margin-bottom:1mm}}
    .coppia img:not(.globo){{flex:1;min-width:0;max-height:42mm;object-fit:contain;margin:0}} .coppia .globo{{width:24mm;flex:none;margin:0}}
    .globo{{display:block;width:60%;margin:1mm auto;break-inside:avoid}} .scheda{{break-inside:avoid}} .scheda p{{text-align:left}}
    ul{{margin:0;padding-left:3mm}} li{{margin-bottom:1mm}} .brevi{{margin-bottom:1.3mm}} .brevi h3{{font-size:8pt;margin:0}} .brevi .occhio{{margin-bottom:.4mm}} .indice+.cols{{break-before:page}}"""
    brevi = "".join(f'<article class="brevi"><div class="occhio">{E(s)}</div><h3>{E(a[0]["titolo"])}</h3></article>' for s, a in notizie if a)
    corpo = f'<header><h1>{E(cfg["giornale"])}</h1><div class="data">{E(data_lunga)}</div><div class="motto">{E(cfg["motto"])}</div></header><div class="indice">{brevi}</div>'
    blocchi = []
    for s, a in notizie:
        blocchi.append((s, "".join(articolo(x) for x in a)))
        if s == "Italia":
            blocchi.append(("Dal Post", post))
    blocchi += [("Atlante del giorno", atlante), ("Accadde oggi", oggi_storia + soluzione)]
    titoli = []
    for titolo, contenuto in blocchi:
        if contenuto:
            titoli.append(titolo)
            corpo += f'<div class="cols"><div class="banner">{E(titolo)}</div>{contenuto}</div>'
    # Il salto pagina va sul contenitore, non sul titolo.
    css += ".cols+.cols{break-before:page}.banner{break-before:auto}"
    return f'<!doctype html><html lang="it"><meta charset="utf-8"><style>@page{{size:{pg["larghezza_mm"]}mm {pg["altezza_mm"]}mm}}{css}</style><body>{corpo}</body></html>', titoli

def stampa(pagina, titoli, out):
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        p = br.new_page()
        p.set_content(pagina, wait_until="load")
        p.evaluate("() => document.fonts.ready")
        pdf = p.pdf(prefer_css_page_size=True, print_background=True, display_header_footer=True,
                    header_template="<span></span>",
                    footer_template='<div style="font-size:6px;width:100%;display:flex;justify-content:space-between;padding:0 4mm"><span>The Branfi Morning Times</span><span><span class="pageNumber"></span> / <span class="totalPages"></span></span></div>',
                    margin={"top": "4mm", "bottom": "6mm", "left": "4mm", "right": "4mm"})
        br.close()
    lettore, scrittore = PdfReader(io.BytesIO(pdf)), PdfWriter()
    for pag in lettore.pages:
        scrittore.add_page(pag)
    norm = lambda s: re.sub(r"\W+", "", s).lower()
    testi = [norm(x.extract_text() or "")[:120] for x in lettore.pages]
    scrittore.add_outline_item("Prima pagina", 0)
    da = 1
    for t in titoli:
        for i in range(da, len(testi)):
            if norm(t) in testi[i]:
                scrittore.add_outline_item(t, i)
                da = i + 1
                break
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as f:
        scrittore.write(f)
    return len(lettore.pages)

def pubblica(cfg, pdf, sito, base, oggi, data_lunga, pagine):
    numeri = sito / "issues"
    numeri.mkdir(parents=True, exist_ok=True)
    for vecchio in numeri.glob("*.pdf"):
        if "Branfi" not in vecchio.name:
            vecchio.unlink()
    nome = f"{oggi:%Y-%m-%d}-Branfi-Morning-Times.pdf"
    shutil.copy(pdf, numeri / nome)
    shutil.copy(pdf, sito / "latest.pdf")
    tutti = sorted(numeri.glob("*.pdf"), reverse=True)
    for vecchio in tutti[14:]:
        vecchio.unlink()
    meta = {"title": cfg["giornale"], "date_iso": f"{oggi:%Y-%m-%d}", "date_display": data_lunga, "filename": nome,
            "pages": pagine, "pdf_url": f"{base}/latest.pdf", "archive_url": f"{base}/issues/{nome}"}
    (sito / "latest.json").write_text(json.dumps(meta, indent=2))
    ora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    voci = "".join(f'<entry><title>{E(cfg["giornale"])} {f.name[:10]}</title><id>urn:branfi:{f.name[:10]}</id><updated>{ora}</updated>'
                   f'<link rel="http://opds-spec.org/acquisition" href="{base}/issues/{f.name}" type="application/pdf"/></entry>' for f in tutti[:14])
    (sito / "opds.xml").write_text(f'<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><id>urn:branfi</id><title>{E(cfg["giornale"])}</title><updated>{ora}</updated>{voci}</feed>')
    (sito / "index.html").write_text(f'<!doctype html><meta charset="utf-8"><title>{E(cfg["giornale"])}</title><h1>{E(cfg["giornale"])}</h1><p><a href="latest.pdf">Edizione di oggi</a> · <a href="report.txt">Rapporto</a></p>')
    (sito / "report.txt").write_text("\n".join(REPORT), encoding="utf-8")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="")
    ap.add_argument("--publish-dir", type=Path, default=Path("dist"))
    args = ap.parse_args()
    cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    oggi = datetime.now(ZoneInfo("Europe/Rome"))
    giorno = oggi.toordinal()
    data_lunga = f"{GIORNI[oggi.weekday()]} {oggi.day} {MESI[oggi.month-1]} {oggi.year}".capitalize()

    args.publish_dir.mkdir(parents=True, exist_ok=True)
    storico = args.publish_dir / "history.json"
    vecchio = safe("storico", lambda: json.loads(storico.read_text()), {}) if storico.exists() else {}
    vecchio = {k: v for k, v in vecchio.items() if isinstance(v, int) and (k.startswith("f:") or 0 < giorno - v < 7)} if isinstance(vecchio, dict) else {}
    cfg["motto"] = safe("frase", lambda: frase_del_giorno(cfg["frasi"], vecchio, giorno), cfg.get("motto", ""))
    visti = set(vecchio)

    log(f"VERSIONE 11, generato il {oggi:%d/%m/%Y %H:%M}")
    notizie = [(s["titolo"], sezione(s, cfg, visti)) for s in cfg["sezioni"]]
    post = safe("Dal Post", lambda: dal_post(cfg, visti), "")
    pag = safe("pagina del giorno", lambda: pagina_del_giorno(oggi), {})
    nazionali = safe("feste", lambda: feste(pag), [])
    atlante = ""
    if nazionali:
        atlante += '<article><div class="occhio">Feste nazionali</div>' + "".join(
            f"<h3>{E(t)}</h3>" + "".join(f"<p>{E(p)}</p>" for p in perche) for t, perche in nazionali) + "</article>"
    atlante += elenco("Bandiere nate oggi", safe("bandiere", lambda: bandiere(oggi), []))
    for nome, chiave, controllo in (("Luogo remoto", "luoghi_remoti", None), ("Confini strani", "confini_strani", None), ("Aeroporto del giorno", "aeroporti", "aeroport")):
        r = rubrica(nome, cfg[chiave], giorno, controllo)
        if r:
            r["nuova"] = bool(atlante)
            atlante += articolo(r)
    q = safe("quiz", lambda: quiz(cfg["quiz_bandiere"], giorno), None)
    soluzione = ""
    if q:
        atlante += f'<article><div class="occhio">Indovina la bandiera</div><img src="{q["foto"]}"><p>Soluzione in ultima pagina.</p></article>'
        soluzione = f'<article><div class="occhio">Soluzione bandiera</div><h3>{E(q["nome"])}</h3>{q["mappa"]}</article>'
    eventi = elenco(f"{oggi.day} {MESI[oggi.month-1]} nella storia", accadde(pag))

    eventi += elenco("Compleanni di oggi", safe("compleanni", lambda: compleanni(oggi), []) or safe("compleanni di riserva", lambda: compleanni(oggi, classifica=False), []))

    totale = sum(len(a) for _, a in notizie)
    if not totale:
        raise SystemExit("Nessun articolo scaricato: non pubblico un giornale vuoto.\n" + "\n".join(REPORT))
    pagina, titoli = componi(cfg, data_lunga, notizie, atlante, eventi, soluzione, post)
    pdf = Path("output/latest.pdf")
    pagine = stampa(pagina, titoli, pdf)
    parole = len(BeautifulSoup(pagina.split("<body>")[1], "lxml").get_text(" ").split())
    log(f"TOTALE: {totale} articoli, {parole} parole, {pagine} pagine")
    vecchio.update({u: giorno for u in visti if u not in vecchio})
    storico.write_text(json.dumps(vecchio))
    pubblica(cfg, pdf, args.publish_dir, args.base_url.rstrip("/"), oggi, data_lunga, pagine)

if __name__ == "__main__":
    main()
