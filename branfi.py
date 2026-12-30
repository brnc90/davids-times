"""The Branfi Morning Times: genera PDF, latest.json e catalogo OPDS."""
import argparse, base64, calendar, hashlib, html, io, json, re, shutil, time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import feedparser, requests, trafilatura, yaml
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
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
    r = requests.get(url, headers=UA, timeout=25, **kw)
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

def telegram(canale, pagine=5):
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
            box, ora = m.select_one("a.tgme_widget_message_link_preview"), m.select_one("a.tgme_widget_message_date time")
            if not box or not ora:
                continue
            titolo, anteprima = box.select_one(".link_preview_title"), box.select_one(".link_preview_description")
            link = box.get("href", "").split("?")[0]
            if not titolo or "ilpost.it/" not in link or any(x in link for x in ("/episodes/", "prime-pagine", "peanuts")):
                continue
            voci[link] = {"title": titolo.get_text(" ", strip=True), "link": link,
                          "summary": anteprima.get_text(" ", strip=True) if anteprima else "",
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
        righe.append(f"<h3>{E(v['title'])}</h3><p>{E(v['summary'])}</p>")
        if len(righe) == cfg.get("notizie_post", 8):
            break
    log(f"DAL POST: {len(righe)} notizie")
    return "<article>" + "".join(righe) + "</article>" if righe else ""

def leggi_feed(fonte):
    if fonte.get("telegram"):
        voci = safe(fonte["nome"] + " (Telegram)", lambda: telegram(fonte["telegram"]), [])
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

def testo(url):
    pagina = get(url).text
    t = trafilatura.extract(pagina, include_comments=False, include_tables=False, favor_precision=True) or ""
    meta = trafilatura.extract_metadata(pagina)
    return [p.strip() for p in t.split("\n") if len(p.strip()) > 40], (meta.image if meta else None)

STOP = set("della delle dello degli dalla nella nelle dopo sono come anche alla alle agli sulla sulle contro ancora perche oggi anni nuovo nuova ecco video foto after with from that this have over says will into about their more".split())

def radici(titolo):
    return {w[:5] for w in re.findall(r"\w{4,}", titolo.lower()) if w not in STOP}

def simili(a, b):
    comuni = len(a & b)
    return comuni >= 3 or (comuni >= 2 and comuni / max(1, min(len(a), len(b))) >= 0.4)

def riassunto(v):
    grezzo = v["content"][0]["value"] if v.get("content") else v.get("summary", "")
    return [p.strip() for p in BeautifulSoup(grezzo, "lxml").get_text("\n").split("\n") if len(p.strip()) > 40]

def pertinente(sez, titolo, link, paragrafi):
    """Controlla di che luogo parla l'articolo, non chi lo pubblica."""
    if not sez.get("luoghi"):
        return True
    cerca = lambda parole, t: len(re.findall(r"\b(?:" + "|".join(parole) + r")", t, re.I)) if parole else 0
    if cerca(sez.get("escludi_titolo"), titolo) or any(x in link for x in sez.get("escludi_link", [])):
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
            if quando and time.time() - calendar.timegm(quando) > ore * 3600:
                continue
            tutto = f"{titolo} {link}".lower()
            if any(k in tutto for k in gossip):
                continue
            lista.append({"titolo": titolo, "link": link, "fonte": fonte["nome"], "posto": posto, "radici": radici(titolo),
                          "riassunto": riassunto(v), "solo_titolo": bool(fonte.get("telegram")), "politica": any(k in tutto for k in politica)})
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
        # Un articolo per fonte a turno, così nessuna testata domina.
        ordine = []
        for i in range(max(map(len, code), default=0)):
            for l in code:
                quanti = 2 if l and l[0]["fonte"] == sez.get("preferita") else 1
                ordine += [x for x in l[i*quanti:(i+1)*quanti] if ammessa(x)]
    scelti, gia = [], []
    for c in ordine:
        if len(scelti) >= sez["articoli"]:
            break
        if c["solo_titolo"] or c["link"] in visti or any(simili(c["radici"], x) for x in gia):
            continue
        paragrafi, immagine = safe(c["link"], lambda: testo(c["link"]), ([], None))
        if sum(len(p.split()) for p in paragrafi) < 80:
            paragrafi = c["riassunto"]
        if sum(len(p.split()) for p in paragrafi) < 30:
            log(f"  SCARTATO (testo non leggibile) {c['fonte']}: {c['link']}")
            continue
        if not pertinente(sez, c["titolo"], c["link"], paragrafi):
            log(f"  SCARTATO (altro luogo) {c['fonte']}: {c['titolo']}")
            continue
        brevi = taglia(paragrafi, cfg["parole_per_articolo"])
        art = {"titolo": c["titolo"], "link": c["link"], "fonte": c["fonte"], "testo": brevi, "tagliato": len(brevi) < len(paragrafi), "foto": None}
        if immagine and not scelti:
            art["foto"] = safe("foto", lambda: img_uri(immagine), None)
        scelti.append(art)
        gia.append(c["radici"])
        visti.add(c["link"])
        log(f"  [{c['testate']} testate] {c['fonte']}: {c['titolo']}")
    log(f"  candidati dopo i filtri: {len(tutte)}")
    log(f"SEZIONE {sez['titolo']}: {len(scelti)} articoli su {sez['articoli']}")
    return scelti

# ---------- Geografia e accadde oggi (Wikipedia / Wikidata) ----------
def wiki(titolo, lingua="it"):
    """Cerca la voce e ne restituisce titolo, introduzione e miniatura."""
    q = {"action": "query", "format": "json", "generator": "search", "gsrsearch": titolo, "gsrlimit": 1,
         "prop": "extracts|pageimages", "exintro": 1, "explaintext": 1, "pithumbsize": 500}
    pagine = get(f"https://{lingua}.wikipedia.org/w/api.php", params=q).json()["query"]["pages"]
    p = next(iter(pagine.values()))
    par = [x for x in p.get("extract", "").split("\n") if len(x) > 30]
    return {"titolo": p["title"], "testo": par, "foto": p.get("thumbnail", {}).get("source")}

def rubrica(nome, elenco, giorno, controllo=None):
    for salto in range(4):
        voce = elenco[(giorno + salto) % len(elenco)]
        r = safe(f"{nome}: {voce}", lambda: wiki(voce), None)
        if r and r["testo"] and (not controllo or controllo in r["titolo"].lower()):
            foto = r["foto"]
            return {"rubrica": nome, "titolo": r["titolo"], "testo": taglia(r["testo"], 170),
                    "foto": safe("foto " + voce, lambda: img_uri(foto), None) if foto else None}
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

def bandiere(oggi):
    q = f"""SELECT DISTINCT ?fLabel ?d WHERE {{ ?f wdt:P31/wdt:P279* wd:Q14660; p:P571/psv:P571 ?v.
      ?v wikibase:timeValue ?d; wikibase:timePrecision 11. FILTER(MONTH(?d)={oggi.month} && DAY(?d)={oggi.day})
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }} }} LIMIT 6"""
    righe = get("https://query.wikidata.org/sparql", params={"query": q, "format": "json"}).json()["results"]["bindings"]
    return [f"{r['fLabel']['value']}: adottata nel {r['d']['value'][:4]}" for r in righe]

def quiz(elenco, giorno):
    nome, file = elenco[giorno % len(elenco)]
    url = f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(file + '.svg')}?width=500"
    return {"nome": nome, "foto": img_uri(url, 500)}

# ---------- Impaginazione ----------
def articolo(a):
    foto = f'<img src="{a["foto"]}">' if a.get("foto") else ""
    corpo = "".join(f"<p>{E(p)}</p>" for p in a["testo"])
    nota = " · estratto" if a.get("tagliato") else ""
    fonte = f'<div class="fonte">{E(a["fonte"])}{nota}</div>' if a.get("fonte") else ""
    occhio = f'<div class="occhio">{E(a["rubrica"])}</div>' if a.get("rubrica") else ""
    return f'<article>{occhio}<h3>{E(a["titolo"])}</h3>{fonte}{foto}{corpo}</article>'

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
    .cols{{column-count:{pg['colonne']};column-gap:3mm;column-rule:.3pt solid #777}}
    .banner{{column-span:all;break-before:page;border-top:1.5pt solid #000;border-bottom:.5pt solid #000;
      font:800 10pt 'Libre Franklin',Arial,sans-serif;text-transform:uppercase;margin:0 0 2mm;padding:.8mm 0}}
    h3{{font:700 9.2pt/1.12 'Playfair Display',Georgia,serif;margin:0 0 .8mm;break-after:avoid}}
    article{{margin-bottom:3mm}} p{{margin:0 0 1mm;text-align:justify;hyphens:auto;orphans:2;widows:2}}
    .fonte,.occhio{{font:700 5.8pt 'Libre Franklin',Arial,sans-serif;text-transform:uppercase;margin-bottom:1mm;break-after:avoid}}
    .occhio{{border-bottom:.5pt solid #000}} img{{width:100%;margin-bottom:1mm}}
    ul{{margin:0;padding-left:3mm}} li{{margin-bottom:1mm}} .brevi{{margin-bottom:1.3mm}} .brevi h3{{font-size:8pt;margin:0}} .brevi .occhio{{margin-bottom:.4mm}} .indice+.cols{{break-before:page}}"""
    brevi = "".join(f'<article class="brevi"><div class="occhio">{E(s)}</div><h3>{E(a[0]["titolo"])}</h3></article>' for s, a in notizie if a)
    corpo = f'<header><h1>{E(cfg["giornale"])}</h1><div class="data">{E(data_lunga)} · {E(cfg["motto"])}</div></header><div class="indice">{brevi}</div>'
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
                    footer_template='<div style="font-size:6px;width:100%;text-align:center"><span class="pageNumber"></span> / <span class="totalPages"></span></div>',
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
    vecchio = {k: v for k, v in vecchio.items() if isinstance(v, int) and 0 < giorno - v < 7} if isinstance(vecchio, dict) else {}
    visti = set(vecchio)

    log(f"VERSIONE 5, generato il {oggi:%d/%m/%Y %H:%M}")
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
        atlante += articolo(r) if r else ""
    q = safe("quiz", lambda: quiz(cfg["quiz_bandiere"], giorno), None)
    soluzione = ""
    if q:
        atlante += f'<article><div class="occhio">Indovina la bandiera</div><img src="{q["foto"]}"><p>Soluzione in ultima pagina.</p></article>'
        soluzione = f'<article><div class="occhio">Soluzione bandiera</div><h3>{E(q["nome"])}</h3></article>'
    eventi = elenco(f"{oggi.day} {MESI[oggi.month-1]} nella storia", accadde(pag))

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
