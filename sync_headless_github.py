# -*- coding: utf-8 -*-
"""
sync_headless_github.py
Robot automático (GitHub Actions) para sincronizar apuntes de ULagos Virtual (Moodle)
y repartir archivos nuevos/actualizados hacia los repositorios de cada ramo vía GitHub API,
con alertas push detalladas vía ntfy (módulo, ubicación y botones de acceso directo).
"""

import base64
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib3
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, urlparse, parse_qs, quote

import requests
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

URL_LOGIN = "https://www.ulagosvirtual.cl/login/index.php"
MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MB límite seguro para GitHub Contents API

# Extensiones de video prohibidas para mantener los repositorios livianos
EXTENSIONES_PROHIBIDAS = (".mp4", ".avi", ".mkv", ".mov", ".flv", ".wmv", ".webm", ".m4v")

# Mapeo palabra clave del curso en Moodle -> Repositorio destino en GitHub
MAPEO_REPOS_CURSOS = {
    "tributaria": "GESTION-TRIBUTARIA-2026",
    "territorial": "DESARROLLO-Y-GESTION-TERRITORIAL-2026",
    "finanzas": "FINANZAS-AVANZADAS-2026",
    "proyectos": "PROYECTOS-2026",
}



import unicodedata as _unicodedata


def _norm_ra(texto: str) -> str:
    s = str(texto or "").strip().lower()
    s = "".join(c for c in _unicodedata.normalize("NFD", s) if _unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s)


REGLAS_MODULO_RA = {
    "DESARROLLO-Y-GESTION-TERRITORIAL-2026": [
        (r"\b(iv|v|vi)\b|\bunidad\s*[456]\b|sistemas productivos|ordenamiento territorial|indicadores de desarrollo", "RA2"),
        (r"\b(i|ii|iii)\b|\bunidad\s*[123]\b|crecimiento economico|espacio geografico|disparidades", "RA1"),
    ],
    "FINANZAS-AVANZADAS-2026": [
        (r"\btema\s*1\b|\bunidad\s*1\b", "RA1"),
        (r"\btema\s*2\b|\bunidad\s*2\b", "RA2"),
        (r"\btema\s*[34]\b|\bunidad\s*[34]\b", "RA3"),
    ],
    "PROYECTOS-2026": [
        (r"ambiental|\bea\b|valoracion", "RA2"),
        (r"social|formulacion|marco logico|privada", "RA1"),
    ],
    "GESTION-TRIBUTARIA-2026": [
        (r"renta|f22|regimenes", "RA3"),
        (r"\biva\b|dl\s*825|f29", "RA2"),
        (r"codigo tributario|fiscaliz|infraccion|delito|notificacion", "RA1"),
    ],
}

REGLAS_KEYWORDS_RA = {
    "DESARROLLO-Y-GESTION-TERRITORIAL-2026": [
        ("General", ["programa", "autoresas", "guia de aprendizaje", "bibliografia"]),
        ("RA2", [
            "04 spl", "dini", "ucinet", "datos.xlsx", "mipe", "cadenas de valor", "cadena de valor",
            "unidad 4", "unidad 5", "unidad 6", "06 ot", "rondinelli", "guttman",
            "subdere", "prot", "ordenamiento territorial", "critic", "indices de desarrollo",
            "ponderar indice", "aislamiento",
        ]),
        ("RA1", [
            "localizacion", "datos base", "manual59", "lira", "crecimiento economico",
            "tecnicas de analisis", "mancilla", "silva 2005", "tesis doctoral", "a smith",
            "liceos", "actividad_mapa", "pib regional", "poblacion", "lorenz", "gini",
            "theil", "convergencia", "figueroa", "riuelme", "reat", "ejemplo 1 te",
            "unidad 3", "disparidades", "concentracion",
        ]),
    ],
    "FINANZAS-AVANZADAS-2026": [
        ("General", ["programa", "guia de aprendizaje", "bibliografia", "gitman", "brealey", "ross"]),
        ("RA3", [
            "estructura de capital", "prorunner", "dividendos", "modigliani", "valoracion",
            "recompra", "eficiencia de mercados",
        ]),
        ("RA2", [
            "activos reales", "flujo de caja", "incertidumbre", "repaso producto",
            "guia finanzas avanzadas",
        ]),
        ("RA1", [
            "intro a las finanzas", "guia introductoria", "riesgo rentabilidad",
            "frontera eficiente", "cpa", "mercado financiero", "mercado de capitales",
            "consumo - inversion", "consumo-inversion", "markowitz", "capm", "fisher",
        ]),
    ],
    "PROYECTOS-2026": [
        ("General", ["pauta para el proyecto", "ideas de proyectos", "notas.pdf", "programa", "rev.docx", "proyecto aceite", "evaluacion integrada de proyectos"]),
        ("RA2", [
            "clase ea", "clse 16 nov", "clase 16 nov", "ambiental", "barzev", "dixon",
            "hedonic", "costo de viaje", "contingente", "seia", "economia abierta",
        ]),
        ("RA1", [
            "clase1", "clase2", "clase3", "clase 1 e social", "clase 2", "clase 3 e social",
            "ortegon", "fontaine", "metodologia-general", "precios-sociales", "girs",
            "residuos", "trabajo 1", "arbol de problemas", "marco logico", "presentacion_2",
            "e social", "evaluacion social", "doc009289",
        ]),
    ],
    "GESTION-TRIBUTARIA-2026": [
        ("General", ["programa", "bibliografia"]),
        ("RA3", ["renta", "f22", "regimen", "pro pyme"]),
        ("RA2", ["iva", "ejerc-", "maestranza bio bio", "f29", "credito fiscal", "dl 825"]),
        ("RA1", ["fiscalizador", "infraccion", "sancion", "delito", "notificacion", "facturas falsas", "codigo tributario"]),
    ],
}


def clasificar_ra_archivo(repo_dest: str, nombre_archivo: str, modulo: str = "", ubicacion: str = ""):
    nom_n = _norm_ra(nombre_archivo)
    mod_n = _norm_ra(modulo)
    ubi_n = _norm_ra(ubicacion)

    for fuente, txt_c in (("archivo_explicito", nom_n), ("modulo_explicito", mod_n), ("ubicacion_explicita", ubi_n)):
        m_ra = re.search(r"\bra\s*([1-5])\b", txt_c)
        if m_ra:
            return f"RA{m_ra.group(1)}", fuente

    for ra_k, kws in REGLAS_KEYWORDS_RA.get(repo_dest or "", []):
        if ra_k == "General" and any(kw in nom_n for kw in kws):
            return "General", "keyword_general"

    for pat, ra_val in REGLAS_MODULO_RA.get(repo_dest or "", []):
        if re.search(pat, mod_n) or re.search(pat, ubi_n):
            return ra_val, "modulo_moodle"

    for ra_k, kws in REGLAS_KEYWORDS_RA.get(repo_dest or "", []):
        if ra_k != "General" and any(kw in nom_n for kw in kws):
            return ra_k, "keyword_tema"

    return "General", "sin_match"



MAPA_APPS_STREAMLIT = {
    "DESARROLLO-Y-GESTION-TERRITORIAL-2026": "https://desarrollo-y-gestion-territorial-2026-azi4k3liecm2g45r97lkff.streamlit.app/",
    "FINANZAS-AVANZADAS-2026": "https://finanzas-avanzadas-2026-nxvqzsfrrtgu9e92javcli.streamlit.app/",
    "PROYECTOS-2026": "https://proyectos-2026-boqbuffwgsafjmtq7nezgh.streamlit.app/",
    "GESTION-TRIBUTARIA-2026": "https://gestion-tributaria-2026-avecwdhabftj7rjnx5knmb.streamlit.app/",
}

_STOPWORDS_ES = {
    "para", "como", "desde", "hasta", "entre", "sobre", "bajo", "ante", "hacia",
    "segun", "mediante", "durante", "contra", "donde", "cuando", "quien", "cual",
    "cuales", "estos", "estas", "aquel", "aquella", "todos", "todas", "otros",
    "otras", "mismo", "misma", "puede", "pueden", "deben", "traves", "forma",
    "nivel", "parte", "clase", "curso", "modulo", "unidad", "tema", "pagina",
    "universidad", "lagos", "ingenieria", "comercial", "asignatura", "semestre",
    "docente", "profesor", "profesora", "alumno", "estudiante", "estudiantes",
    "aprendizaje", "resultado", "resultados", "evaluacion", "evaluaciones",
    "actividad", "actividades", "bibliografia", "general", "objetivo", "objetivos",
    "contenidos", "contenido", "horas", "creditos", "semana", "semanas", "fecha",
    "ponderacion", "criterio", "criterios", "desempeno", "evidencia", "evidencias",
    "proceso", "producto", "taller", "control", "prueba", "guia", "programa",
    "chile", "osorno", "puerto", "montt", "ulagos", "2024", "2025", "2026",
}

_PYPDF_LISTO = None


def _asegurar_pypdf() -> bool:
    global _PYPDF_LISTO
    if _PYPDF_LISTO is not None:
        return _PYPDF_LISTO
    try:
        import pypdf  # noqa: F401
        _PYPDF_LISTO = True
        return True
    except ImportError:
        try:
            import subprocess
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "pypdf"],
                capture_output=True,
                timeout=60,
            )
            if r.returncode == 0:
                import pypdf  # noqa: F401
                print("[CAPA 4] pypdf instalado en vivo OK.")
                _PYPDF_LISTO = True
                return True
        except Exception:
            pass
    _PYPDF_LISTO = False
    return False


def _formatear_tamano(num_bytes: int) -> str:
    kb = num_bytes / 1024.0
    if kb >= 1024.0:
        return f"{kb / 1024.0:.1f} MB".replace(".", ",")
    return f"{max(1, int(round(kb)))} KB"


def _tokenizar_palabras_clave(texto: str) -> list:
    norm = _norm_ra(texto)
    toks = re.findall(r"[a-z]{4,}", norm)
    return [t for t in toks if t not in _STOPWORDS_ES]


def analizar_pdf_en_memoria(nombre_archivo: str, data: bytes, max_pags: int = 3) -> dict:
    info = {
        "paginas": None,
        "titulo_pdf": "",
        "texto_muestra": "",
        "es_programa": False,
        "texto_programa": "",
    }
    if not nombre_archivo.lower().endswith(".pdf") or not data or not _asegurar_pypdf():
        return info

    nom_n = _norm_ra(nombre_archivo)
    es_prog = any(k in nom_n for k in ("programa", "guia de aprendizaje", "silabo", "planificacion", "cronograma"))
    info["es_programa"] = es_prog

    try:
        import io as _io
        from pypdf import PdfReader
        reader = PdfReader(_io.BytesIO(data))
        n_pags = len(reader.pages)
        info["paginas"] = n_pags

        lim = min(n_pags, 15 if es_prog else max_pags)
        trozos = []
        for idx_p in range(lim):
            try:
                t_p = reader.pages[idx_p].extract_text() or ""
                if t_p.strip():
                    trozos.append(t_p)
            except Exception:
                pass

        texto_junto = "\n".join(trozos)
        info["texto_muestra"] = texto_junto[:4500]
        if es_prog:
            info["texto_programa"] = texto_junto[:24000]

        titulo_cand = ""
        if trozos:
            for ln in trozos[0].splitlines():
                ln_c = re.sub(r"\s+", " ", ln).strip()
                ln_n = _norm_ra(ln_c)
                if len(ln_c) < 6 or len(ln_c) > 95:
                    continue
                if any(g in ln_n for g in ("universidad de los lagos", "facultad de", "departamento de", "ingenieria comercial", "campus osorno", "semestre")):
                    continue
                if re.fullmatch(r"[\d\s/\-.:]+", ln_c):
                    continue
                titulo_cand = ln_c
                break
        if not titulo_cand and reader.metadata and getattr(reader.metadata, "title", None):
            t_meta = re.sub(r"\s+", " ", str(reader.metadata.title)).strip()
            if 5 <= len(t_meta) <= 95 and not t_meta.lower().startswith(("microsoft", "powerpoint", "slide", "untitled")):
                titulo_cand = t_meta
        info["titulo_pdf"] = titulo_cand[:85]
    except Exception:
        pass
    return info


def aprender_ra_desde_programas(items_curso: list) -> dict:
    from collections import Counter
    bloques_ra = {}
    pat_ra = re.compile(
        r"(?:resultado\s+de\s+aprendizaje|resultados\s+de\s+aprendizaje|\bra)\s*[:\-n°º#.]*\s*([1-5])\b",
        re.IGNORECASE,
    )

    for it in items_curso:
        meta_pdf = it.get("meta_pdf") or {}
        if not meta_pdf.get("es_programa"):
            continue
        txt_p = meta_pdf.get("texto_programa") or ""
        if len(txt_p) < 120:
            continue
        matches = list(pat_ra.finditer(txt_p))
        if len(matches) < 2:
            continue
        for i_m, m in enumerate(matches):
            ra_key = f"RA{m.group(1)}"
            ini = m.start()
            fin = matches[i_m + 1].start() if (i_m + 1) < len(matches) else min(len(txt_p), ini + 2500)
            bloques_ra.setdefault(ra_key, []).append(txt_p[ini:fin])

    if len(bloques_ra) < 2:
        return {}

    contadores = {ra_k: Counter(_tokenizar_palabras_clave(" ".join(segs))) for ra_k, segs in bloques_ra.items()}
    df_doc = Counter()
    for cnt in contadores.values():
        for w in cnt:
            df_doc[w] += 1

    n_ras = len(contadores)
    perfil = {}
    for ra_k, cnt in contadores.items():
        elegidas = [w for w, freq in cnt.most_common(45) if df_doc[w] < n_ras or freq >= 3][:22]
        if elegidas:
            perfil[ra_k] = elegidas
    return perfil


def clasificar_ra_con_capa4(
    repo_dest: str,
    nombre_archivo: str,
    modulo: str,
    ubicacion: str,
    meta_pdf: dict,
    perfil_programa: dict,
):
    ra, motivo = clasificar_ra_archivo(repo_dest, nombre_archivo, modulo, ubicacion)
    if ra != "General" or motivo == "keyword_general":
        return ra, motivo

    txt_pdf = _norm_ra((meta_pdf or {}).get("texto_muestra", ""))
    if len(txt_pdf) < 40:
        return ra, motivo

    m_ex = re.search(r"(?:resultado\s+de\s+aprendizaje|\bra)\s*[:\-n°º]*\s*([1-5])\b", txt_pdf[:1800])
    if m_ex:
        return f"RA{m_ex.group(1)}", "pdf_explicito"

    if perfil_programa:
        toks_doc = set(_tokenizar_palabras_clave(txt_pdf))
        puntajes = {}
        for ra_k, kws_p in perfil_programa.items():
            hits = sum(1 for w in kws_p if w in toks_doc)
            if hits:
                puntajes[ra_k] = hits
        if puntajes:
            orden = sorted(puntajes.items(), key=lambda x: x[1], reverse=True)
            mejor_ra, mejor_pts = orden[0]
            seg_pts = orden[1][1] if len(orden) > 1 else 0
            if mejor_pts >= 2 and mejor_pts > seg_pts:
                return mejor_ra, "pdf_programa_auto"

    mejor_kw_ra, mejor_kw_hits = None, 0
    for ra_k, kws in REGLAS_KEYWORDS_RA.get(repo_dest or "", []):
        if ra_k == "General":
            continue
        hits = sum(1 for kw in kws if kw in txt_pdf)
        if hits > mejor_kw_hits:
            mejor_kw_hits = hits
            mejor_kw_ra = ra_k
    if mejor_kw_ra and mejor_kw_hits >= 1:
        return mejor_kw_ra, "pdf_contenido"

    return ra, motivo



_RE_LINK_REUNION = re.compile(
    r"https?://(?:meet\.google\.com/[a-z0-9\-]+|(?:[a-z0-9\-]+\.)?zoom\.us/j/[\w?=&\-]+|teams\.microsoft\.com/l/meetup-join/[^\s<>]+)",
    re.IGNORECASE,
)

_RE_TEXTO_URGENTE = re.compile(
    r"\b(control|prueba|evaluaci[oó]n|examen|fecha|viernes|lunes|martes|mi[eé]rcoles|jueves|s[aá]bado|virtual|meet|zoom|suspend|cambio|reprogram|entrega|plazo|tachado)\b",
    re.IGNORECASE,
)


def extraer_bloques_texto_curso(soup: BeautifulSoup, url_base: str = ""):
    links_reunion = []
    vistos_lk = set()

    def _add_link(u: str):
        u_c = u.strip().rstrip(".,;)")
        if u_c and u_c not in vistos_lk:
            vistos_lk.add(u_c)
            links_reunion.append(u_c)

    contenedor = soup.select_one("#region-main .course-content") or soup.select_one("#region-main") or soup
    for a in contenedor.find_all("a", href=True):
        m = _RE_LINK_REUNION.search(a["href"])
        if m:
            _add_link(m.group(0))

    selectores = [
        ".course-content .summary",
        ".course-content .summarytext",
        ".course-content li.modtype_label .contentwithoutlink",
        ".course-content li.modtype_label .no-overflow",
        ".course-content .activity-description",
    ]
    nodos = []
    for sel in selectores:
        nodos.extend(contenedor.select(sel))

    ruido_ui = {
        "marcar como hecha", "hecho", "por hacer", "ver", "abrir", "cerrar",
        "progreso general", "haga clic aqui para entrar al curso",
    }
    lineas = []
    vistas_l = set()

    for nodo in nodos:
        clon = BeautifulSoup(str(nodo), "html.parser")
        for tag_del in clon.find_all(["del", "s", "strike"]):
            t_d = re.sub(r"\s+", " ", tag_del.get_text(" ", strip=True)).strip()
            if t_d:
                tag_del.replace_with(f"[TACHADO: {t_d}]")

        bruto = clon.get_text("\n", strip=True)
        for m in _RE_LINK_REUNION.finditer(bruto):
            _add_link(m.group(0))

        for ln in bruto.splitlines():
            ln_c = re.sub(r"\s+", " ", ln).strip()
            if len(ln_c) < 6 or len(ln_c) > 260:
                continue
            if _norm_ra(ln_c) in ruido_ui:
                continue
            if ln_c not in vistas_l:
                vistas_l.add(ln_c)
                lineas.append(ln_c)

    return lineas[:120], links_reunion[:10]


def notificar_avisos_texto_ntfy(reporte: dict):
    avisos = reporte.get("avisos_texto", [])
    if not avisos:
        return

    bloques = []
    primer_meet = ""
    primer_moodle = "https://www.ulagosvirtual.cl/my/"
    es_urg = False

    for idx, av in enumerate(avisos[:5]):
        if idx == 0:
            primer_moodle = av.get("url_moodle") or primer_moodle
        if av.get("nuevos_links") and not primer_meet:
            primer_meet = av["nuevos_links"][0]
        if av.get("es_urgente"):
            es_urg = True

        corto = str(av["repo"]).replace("-2026", "").replace("DESARROLLO-Y-GESTION-", "").replace("GESTION-", "")
        lineas_b = [f"■ {corto}:"]
        for ln in av.get("nuevas_lineas", [])[:6]:
            lineas_b.append(f"  • {ln}")
        for lk in av.get("nuevos_links", [])[:2]:
            lineas_b.append(f"  Reunión: {lk}")
        bloques.append("\n".join(lineas_b))

    acciones = []
    if primer_meet:
        acciones.append(("Entrar a clase", primer_meet))
    acciones.append(("Ir a Moodle", primer_moodle))

    enviar_ntfy(
        titulo=f"ULagos Aviso en Texto ({len(avisos)} ramo(s))",
        mensaje="\n\n".join(bloques),
        prioridad="urgent" if es_urg else "high",
        click_url=primer_meet or primer_moodle,
        acciones=acciones,
    )


def limpiar_nombre(nombre: str) -> str:
    limpio = re.sub(r'[\\/*?:"<>|]', "", str(nombre)).strip()
    limpio = re.sub(r"\s+", " ", limpio)
    return limpio[:120] if limpio else "documento"


def limpiar_texto_ui(texto: str, max_len: int = 80) -> str:
    limpio = re.sub(r"\s+", " ", str(texto or "")).strip()
    limpio = re.sub(r"^(Ir a|Mostrar solo|Sección actual)\s*[:\-]?\s*", "", limpio, flags=re.IGNORECASE)
    return limpio[:max_len] if limpio else ""


def detectar_repo_destino(nombre_curso: str):
    low = nombre_curso.lower()
    for clave, repo in MAPEO_REPOS_CURSOS.items():
        if clave in low:
            return repo
    return None


def git_blob_sha(contenido: bytes) -> str:
    """Calcula el SHA-1 exacto de un blob de Git para evitar commits duplicados."""
    header = f"blob {len(contenido)}\0".encode("utf-8")
    return hashlib.sha1(header + contenido).hexdigest()


def configurar_driver_headless():
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1366,768")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--allow-running-insecure-content")
    options.add_argument("--lang=es-CL")
    options.add_argument("--accept-lang=es-CL,es;q=0.9")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    options.set_capability("acceptInsecureCerts", True)
    options.add_experimental_option("excludeSwitches", ["enable-logging", "enable-automation"])

    ruta_chrome = (
        shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    ruta_driver = shutil.which("chromedriver")

    if ruta_chrome:
        options.binary_location = ruta_chrome
    if ruta_chrome and ruta_driver:
        return webdriver.Chrome(service=Service(executable_path=ruta_driver), options=options)
    return webdriver.Chrome(options=options)


def iniciar_sesion_moodle(usuario: str, dominio: str, clave: str):
    driver = configurar_driver_headless()
    paso = "Abriendo portal ULagos Virtual"
    try:
        driver.set_page_load_timeout(40)
        driver.get(URL_LOGIN)

        paso = "Buscando campo de usuario"
        xpath_usuario = (
            "//input[@placeholder='Usuario' or @placeholder='Username' "
            "or @name='username' or @id='username' or @type='text']"
        )
        caja_usuario = WebDriverWait(driver, 25).until(
            EC.presence_of_element_located((By.XPATH, xpath_usuario))
        )
        caja_usuario.clear()
        caja_usuario.send_keys(usuario.strip())

        paso = "Seleccionando dominio"
        selects = driver.find_elements(By.XPATH, "//select")
        if selects:
            menu = Select(selects[0])
            try:
                menu.select_by_visible_text(dominio)
            except Exception:
                for opt in menu.options:
                    if dominio in opt.text or dominio in (opt.get_attribute("value") or ""):
                        opt.click()
                        break

        paso = "Ingresando contraseña"
        xpath_clave = "//input[@placeholder='Contraseña' or @placeholder='Password' or @type='password']"
        caja_clave = driver.find_element(By.XPATH, xpath_clave)
        caja_clave.clear()
        caja_clave.send_keys(clave)

        paso = "Enviando formulario de login"
        xpath_boton = (
            "//button[contains(text(), 'Iniciar') or contains(text(), 'Acceder') "
            "or contains(text(), 'Log in') or @type='submit'] | //input[@type='submit']"
        )
        boton = driver.find_element(By.XPATH, xpath_boton)
        driver.execute_script("arguments[0].click();", boton)

        paso = "Esperando ingreso al Área Personal"
        WebDriverWait(driver, 35).until(lambda d: "login" not in d.current_url.lower())
        time.sleep(2.5)

        html_dash = driver.page_source
        cookies = driver.get_cookies()
    except Exception as e:
        url_err = ""
        try:
            url_err = driver.current_url
        except Exception:
            pass
        driver.quit()
        raise RuntimeError(f"Error en '{paso}' (URL: {url_err}): {type(e).__name__}: {e}") from e

    driver.quit()

    sesion = requests.Session()
    for c in cookies:
        sesion.cookies.set(c["name"], c["value"])
    sesion.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    })
    return sesion, html_dash


def detectar_pestana_activa(soup: BeautifulSoup) -> str:
    """Detecta el nombre de la pestaña activa en cursos Moodle con formato Onetopic/Tabs."""
    selectores = [
        ".nav-tabs .nav-link.active",
        "ul.nav-tabs li.active a",
        ".tabs .tab.active",
        ".single-section .sectionname",
        ".course-content .section.main .sectionname",
    ]
    for sel in selectores:
        el = soup.select_one(sel)
        if el:
            txt = limpiar_texto_ui(el.get_text(" ", strip=True))
            if txt:
                return txt
    return ""


def obtener_modulo_de_enlace(tag, fallback: str = "General") -> str:
    """Sube por el árbol DOM desde un enlace para encontrar el nombre del módulo/sección."""
    actual = tag
    for _ in range(12):
        if actual is None:
            break
        actual = actual.parent
        if actual is None or not getattr(actual, "attrs", None):
            break

        clases = actual.get("class") or []
        el_id = str(actual.get("id") or "")
        data_for = str(actual.get("data-for") or "")

        es_seccion = (
            re.match(r"^section-\d+$", el_id) is not None
            or data_for == "section"
            or any(c in ("section", "course-section", "single-section") for c in clases)
        )
        if es_seccion:
            data_name = actual.get("data-sectionname") or actual.get("aria-label")
            if data_name:
                limpio = limpiar_texto_ui(data_name)
                if limpio:
                    return limpio
            for sel in (".sectionname", ".section-title", "h3", "h2"):
                cab = actual.select_one(sel)
                if cab:
                    limpio = limpiar_texto_ui(cab.get_text(" ", strip=True))
                    if limpio:
                        return limpio

    return limpiar_texto_ui(fallback) or "General"


def extraer_pestanas_curso(url_curso: str, soup: BeautifulSoup) -> list:
    """Devuelve lista ordenada de tuplas (url_seccion, titulo_pestana)."""
    qs_base = parse_qs(urlparse(url_curso).query)
    curso_id = qs_base.get("id", [None])[0]
    urls_sec = {}

    for a in soup.find_all("a", href=True):
        href_abs = urljoin(url_curso, a["href"])
        es_sec = False
        if "course/section.php" in href_abs:
            es_sec = True
        elif curso_id and "course/view.php" in href_abs and "section=" in href_abs:
            qs_link = parse_qs(urlparse(href_abs).query)
            if qs_link.get("id", [None])[0] == curso_id:
                es_sec = True

        if es_sec:
            titulo = limpiar_texto_ui(a.get("title") or a.get_text(" ", strip=True))
            if href_abs not in urls_sec or (not urls_sec[href_abs] and titulo):
                urls_sec[href_abs] = titulo

    return sorted(urls_sec.items(), key=lambda x: x[0])


def extraer_nombre_carpeta(soup_carpeta: BeautifulSoup, fallback: str = "") -> str:
    for sel in (".page-header-headings h1", "#region-main h2", "h2", "h1"):
        el = soup_carpeta.select_one(sel)
        if el:
            txt = limpiar_texto_ui(el.get_text(" ", strip=True), max_len=65)
            if txt and txt.lower() not in ("navegación", "área personal"):
                return txt
    if soup_carpeta.title:
        txt = soup_carpeta.title.get_text(" ", strip=True).split(":")[-1]
        txt = limpiar_texto_ui(txt, max_len=65)
        if txt:
            return txt
    return limpiar_texto_ui(fallback, max_len=65) or "Carpeta Moodle"


def descargar_recurso_memoria(sesion: requests.Session, url: str, num: int, nombre_sugerido=None):
    """Descarga un recurso de Moodle a memoria y devuelve (estado, nombre_archivo, bytes)."""
    ruta_url = urlparse(url).path.lower()
    if ruta_url.endswith(EXTENSIONES_PROHIBIDAS):
        print(f"  [IGNORADO - VIDEO] {os.path.basename(ruta_url)}")
        return "ignorados", None, None

    url_directa = url + "&redirect=1" if "view.php" in url and "redirect=1" not in url else url
    try:
        res = sesion.get(url_directa, verify=False, stream=True, timeout=25)
    except Exception:
        return "ignorados", None, None

    if res.status_code != 200:
        res.close()
        return "ignorados", None, None

    content_type = res.headers.get("Content-Type", "").lower()

    if "video/" in content_type:
        res.close()
        print(f"  [IGNORADO - VIDEO] {nombre_sugerido or url} ({content_type})")
        return "ignorados", None, None

    if "text/html" in content_type:
        soup_html = BeautifulSoup(res.text, "html.parser")
        titulo = (
            soup_html.find("h2").text
            if soup_html.find("h2")
            else (soup_html.title.text.replace("Curso:", "").strip() if soup_html.title else "Documento_Moodle")
        )
        titulo_limpio = limpiar_nombre(titulo)
        enlace_archivo = None

        objeto_pdf = soup_html.find("object", type="application/pdf")
        if objeto_pdf and "data" in objeto_pdf.attrs:
            enlace_archivo = objeto_pdf["data"]
        else:
            for a in soup_html.find_all("a", href=True):
                href = a["href"].lower()
                if urlparse(href).path.endswith(EXTENSIONES_PROHIBIDAS):
                    continue
                if "pluginfile.php" in href or any(
                    href.endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".zip"]
                ):
                    enlace_archivo = a["href"]
                    break

        if enlace_archivo:
            return descargar_recurso_memoria(sesion, urljoin(url, enlace_archivo), num, titulo_limpio)
        return "ignorados", None, None

    nombre_base = nombre_sugerido if nombre_sugerido else f"apunte_{num}"
    ext_final = ""

    if "Content-Disposition" in res.headers:
        cd = res.headers["Content-Disposition"]
        if "filename*=" in cd or "filename=" in cd:
            if "filename*=" in cd:
                from urllib.parse import unquote
                raw_fn = cd.split("filename*=")[1].split(";")[0].strip("\"' ")
                nombre_real = unquote(raw_fn.split("''", 1)[-1])
            else:
                nombre_real = cd.split("filename=")[1].split(";")[0].strip("\"' ").replace('"', "")
                try:
                    nombre_real = nombre_real.encode("latin-1").decode("utf-8")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    pass
            _, ext = os.path.splitext(nombre_real)
            if ext:
                ext_final = ext.lower()
                if not nombre_sugerido:
                    nombre_base = nombre_real[:-len(ext)]

    if not ext_final:
        if "spreadsheet" in content_type or "excel" in content_type:
            ext_final = ".xlsx"
        elif "word" in content_type:
            ext_final = ".docx"
        elif "presentation" in content_type or "powerpoint" in content_type:
            ext_final = ".pptx"
        elif "zip" in content_type:
            ext_final = ".zip"
        else:
            ext_final = ".pdf"

    # Filtro anti-videos en streaming antes de bajar el cuerpo a RAM
    if ext_final in EXTENSIONES_PROHIBIDAS or (
        nombre_sugerido and nombre_sugerido.lower().endswith(EXTENSIONES_PROHIBIDAS)
    ):
        res.close()
        print(f"  [IGNORADO - VIDEO] {limpiar_nombre(nombre_base)}{ext_final}")
        return "ignorados", None, None

    # Filtro previo por cabecera Content-Length para no descargar archivos gigantes
    content_length = res.headers.get("Content-Length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_FILE_BYTES:
        res.close()
        mb = int(content_length) / (1024 * 1024)
        print(f"  [IGNORADO - PESADO] {limpiar_nombre(nombre_base)}{ext_final} ({mb:.1f} MB)")
        return "ignorados", None, None

    contenido = res.content
    if len(contenido) == 0 or len(contenido) > MAX_FILE_BYTES:
        return "ignorados", None, None

    nombre_archivo = limpiar_nombre(nombre_base) + ext_final
    if nombre_archivo.lower().endswith(EXTENSIONES_PROHIBIDAS):
        print(f"  [IGNORADO - VIDEO] {nombre_archivo}")
        return "ignorados", None, None

    return "ok", nombre_archivo, contenido


class ClienteGitHubSync:
    def __init__(self, token: str, owner: str):
        self.owner = owner
        self.token = token
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.cache_dirs = {}

    def listar_carpeta(self, repo: str, carpeta: str) -> dict:
        clave = f"{repo}/{carpeta}"
        if clave in self.cache_dirs:
            return self.cache_dirs[clave]

        url = f"https://api.github.com/repos/{self.owner}/{repo}/contents/{quote(carpeta)}"
        r = self.session.get(url, timeout=20)
        mapa = {}
        if r.status_code == 200 and isinstance(r.json(), list):
            for item in r.json():
                if item.get("type") == "file":
                    mapa[item["name"]] = item["sha"]
        self.cache_dirs[clave] = mapa
        return mapa

    def subir_si_cambio(self, repo: str, carpeta: str, nombre_archivo: str, contenido: bytes) -> str:
        """
        Retorna: 'nuevo' | 'actualizado' | 'sin_cambios' | 'error'
        """
        existentes = self.listar_carpeta(repo, carpeta)
        sha_local = git_blob_sha(contenido)
        sha_remoto = existentes.get(nombre_archivo)

        if sha_remoto == sha_local:
            return "sin_cambios"

        ruta = f"{carpeta}/{nombre_archivo}"
        url = f"https://api.github.com/repos/{self.owner}/{repo}/contents/{quote(ruta)}"
        payload = {
            "message": f"Robot Moodle: {'actualizar' if sha_remoto else 'agregar'} {nombre_archivo}",
            "content": base64.b64encode(contenido).decode("ascii"),
        }
        if sha_remoto:
            payload["sha"] = sha_remoto

        r = self.session.put(url, json=payload, timeout=35)
        if r.status_code in (200, 201):
            nuevo_sha = r.json().get("content", {}).get("sha", sha_local)
            existentes[nombre_archivo] = nuevo_sha
            return "actualizado" if sha_remoto else "nuevo"

        print(f"  [ERROR GitHub {r.status_code}] {repo}/{ruta}: {r.text[:180]}")
        return "error"


def sanitizar_url_ntfy(url: str) -> str:
    return (url or "").replace(";", "%3B").replace(",", "%2C").strip()


def enviar_ntfy(
    titulo: str,
    mensaje: str,
    prioridad: str = "default",
    click_url: str = "",
    acciones: list = None,
):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    headers = {
        "Title": titulo.encode("utf-8"),
        "Priority": prioridad,
        "Tags": "books,mortar_board",
    }
    if click_url:
        headers["Click"] = sanitizar_url_ntfy(click_url)
    if acciones:
        partes = []
        for etiqueta, url in acciones[:3]:
            url_limpia = sanitizar_url_ntfy(url)
            if url_limpia:
                partes.append(f"view, {etiqueta}, {url_limpia}")
        if partes:
            headers["Actions"] = "; ".join(partes).encode("utf-8")
    try:
        r = requests.post(
            f"https://ntfy.sh/{quote(topic)}",
            data=mensaje.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
        print(f"[NTFY] Estado envío: {r.status_code}")
    except Exception as e:
        print(f"[NTFY] Error al enviar: {e}")



def construir_resumen_markdown(reporte: dict, gh_owner: str) -> str:
    lineas = [
        "# Radar ULagos Virtual — Resumen por RA",
        "",
        f"**Última sincronización:** {reporte.get('fecha_chile', '-')} | "
        f"**Cursos:** {reporte.get('resumen', {}).get('cursos_revisados', 0)} | "
        f"**Al día:** {reporte.get('resumen', {}).get('sin_cambios', 0)} | "
        f"**Nuevos:** {reporte.get('resumen', {}).get('nuevos_subidos', 0)}",
        "",
    ]

    avisos = reporte.get("avisos_texto", [])
    if avisos:
        lineas.append("## Avisos recientes en texto / Meet")
        for av in avisos:
            lineas.append(f"### {av.get('repo', '')}")
            for ln in av.get("nuevas_lineas", [])[:8]:
                lineas.append(f"- {ln}")
            for lk in av.get("nuevos_links", []):
                lineas.append(f"- [Entrar a reunión]({lk})")
        lineas.append("")

    novedades = reporte.get("novedades_detalle", [])
    if novedades:
        lineas.append(f"## Últimas novedades ({len(novedades)})")
        lineas.append("| RA | Ramo | Archivo | Módulo | Detalle |")
        lineas.append("| :--- | :--- | :--- | :--- | :--- |")
        for it in novedades:
            link_gh = f"https://github.com/{gh_owner}/{it['repo']}/blob/main/{quote(it['ruta_repo'])}"
            det = f"{it.get('tamano_txt', '')}" + (f" · {it['paginas']}p" if it.get("paginas") else "")
            lineas.append(
                f"| **{it.get('ra', 'General')}** | `{it['repo']}` | "
                f"[{it['archivo']}]({link_gh}) | {it.get('modulo', '-')} | {det or '-'} |"
            )
        lineas.append("")

    lineas.append("## Mapa completo por Asignatura y RA")
    for r_key, r_info in reporte.get("repos", {}).items():
        if r_key not in MAPA_APPS_STREAMLIT:
            continue
        ra_map = r_info.get("resumen_ra") or {}
        res_txt = " · ".join(f"**{k}:** {v}" for k, v in sorted(ra_map.items()))
        app_u = MAPA_APPS_STREAMLIT.get(r_key, "")
        lineas.append(f"### {r_key}")
        lineas.append(f"{r_info.get('curso', '')} — {res_txt}" + (f" · [Abrir App]({app_u})" if app_u else ""))
        lineas.append("")
        lineas.append("| RA | Archivo | Módulo | Info |")
        lineas.append("| :--- | :--- | :--- | :--- |")
        det_ord = sorted(r_info.get("archivos_detalle", []), key=lambda x: (x.get("ra", ""), x.get("archivo", "").lower()))
        for d_it in det_ord:
            link_gh = f"https://github.com/{gh_owner}/{r_key}/blob/main/{quote(d_it.get('ruta_repo', ''))}"
            info_s = str(d_it.get("tamano") or "")
            if d_it.get("paginas"):
                info_s = f"{info_s} · {d_it['paginas']}p" if info_s else f"{d_it['paginas']}p"
            lineas.append(
                f"| **{d_it.get('ra', 'General')}** | [{d_it['archivo']}]({link_gh}) | "
                f"{d_it.get('modulo', '-')} | {info_s or '-'} |"
            )
        lineas.append("")

    return "\n".join(lineas) + "\n"


def subir_archivo_raiz_repo(gh_client, repo_dest: str, nombre_archivo: str, contenido: bytes) -> str:
    url = f"https://api.github.com/repos/{gh_client.owner}/{repo_dest}/contents/{quote(nombre_archivo)}"
    sha_remoto = None
    r_get = gh_client.session.get(url, timeout=20)
    if r_get.status_code == 200:
        sha_remoto = r_get.json().get("sha")
    if sha_remoto == git_blob_sha(contenido):
        return "sin_cambios"
    payload = {
        "message": f"Robot Moodle: actualizar {nombre_archivo}",
        "content": base64.b64encode(contenido).decode("ascii"),
    }
    if sha_remoto:
        payload["sha"] = sha_remoto
    r_put = gh_client.session.put(url, json=payload, timeout=30)
    return "actualizado" if r_put.status_code in (200, 201) else f"error_{r_put.status_code}"


def notificar_novedades_ntfy(reporte: dict, gh_owner: str):
    detalles = reporte.get("novedades_detalle", [])
    modo_prueba = os.environ.get("NTFY_TEST", "false").lower() == "true"
    url_lista_completa = f"https://github.com/{gh_owner}/github-context-extractor/blob/main/RESUMEN_ULAGOS.md"

    if detalles:
        primer = detalles[0]
        primer_link_gh = f"https://github.com/{gh_owner}/{primer['repo']}/blob/main/{quote(primer['ruta_repo'])}"
        primer_link_moodle = primer.get("url_moodle") or "https://www.ulagosvirtual.cl/my/"
        primer_link_app = MAPA_APPS_STREAMLIT.get(primer["repo"], "")

        if len(detalles) <= 6:
            bloques = []
            for item in detalles:
                etq_ra = f" [{item.get('ra', 'General')}]" if item.get("ra") else ""
                ext_up = os.path.splitext(item["archivo"])[1].lstrip(".").upper() or "DOC"
                partes_meta = [ext_up]
                if item.get("tamano_txt"):
                    partes_meta.append(item["tamano_txt"])
                if item.get("paginas"):
                    partes_meta.append(f"{item['paginas']} págs")
                linea_meta = " · ".join(partes_meta)

                linea_tit = ""
                tit_pdf = item.get("titulo_detectado") or ""
                if tit_pdf and (
                    item["archivo"].lower().startswith(("apunte_", "doc0"))
                    or _norm_ra(tit_pdf)[:18] not in _norm_ra(item["archivo"])
                ):
                    linea_tit = f"\n  Portada: {tit_pdf}"

                bloques.append(
                    f"• {item['etiqueta']} {item['repo']}{etq_ra}\n"
                    f"  Módulo: {item['modulo']} ({item['ubicacion']})\n"
                    f"  Archivo: {item['archivo']} ({linea_meta}){linea_tit}"
                )
            cuerpo = "\n\n".join(bloques)
            acciones = [("Ver en GitHub", primer_link_gh)]
            if primer_link_moodle:
                acciones.append(("Ir a Moodle", primer_link_moodle))
            if primer_link_app:
                acciones.append(("Abrir App", primer_link_app))
            click_dest = primer_link_gh
        else:
            # Lote grande (>6): formato compacto agrupado por ramo para que quepa completo en ntfy
            por_repo = {}
            for it in detalles:
                por_repo.setdefault(it["repo"], []).append(it)
            lineas = []
            for r_nom, lst in por_repo.items():
                corto = r_nom.replace("-2026", "").replace("DESARROLLO-Y-GESTION-", "").replace("GESTION-", "")
                lineas.append(f"■ {corto} ({len(lst)}):")
                for it in lst:
                    ra = it.get("ra", "General")
                    p_str = f" · {it['paginas']}p" if it.get("paginas") else ""
                    t_str = it.get("tamano_txt", "")
                    meta = f" ({t_str}{p_str})" if (t_str or p_str) else ""
                    lineas.append(f"  • [{ra}] {it['archivo']}{meta}")
            cuerpo = "\n".join(lineas)
            if len(cuerpo.encode("utf-8")) > 3700:
                cuerpo = cuerpo[:3200].rsplit("\n", 1)[0] + "\n... (abre 'Lista completa' para ver todos)"
            acciones = [
                ("Lista completa", url_lista_completa),
                ("Ir a Moodle", primer_link_moodle),
            ]
            if primer_link_app:
                acciones.append(("Abrir App", primer_link_app))
            click_dest = url_lista_completa

        enviar_ntfy(
            titulo=f"ULagos Virtual: {len(detalles)} novedad(es)",
            mensaje=cuerpo,
            prioridad="high",
            click_url=click_dest,
            acciones=acciones,
        )
    elif modo_prueba:
        res = reporte["resumen"]
        url_repo = f"https://github.com/{gh_owner}/moodle-hybrid-scraper"
        lineas_ra = [
            f"Corrida: {reporte['fecha_chile']} | Cada 3h (08:00-23:00 CL)",
            f"Cursos: {res['cursos_revisados']} | Al día: {res['sin_cambios']} | Nuevos: {res['nuevos_subidos']}",
            "",
            "Mapa inteligente por RA:",
        ]
        for r_key, r_info in reporte.get("repos", {}).items():
            if r_key not in MAPA_APPS_STREAMLIT:
                continue
            corto = r_key.replace("-2026", "").replace("DESARROLLO-Y-GESTION-", "").replace("GESTION-", "")
            ra_map = r_info.get("resumen_ra") or {}
            desglose = " | ".join(f"{k}: {v}" for k, v in sorted(ra_map.items()))
            auto_tag = " [Auto-Prog]" if r_info.get("programa_ra_auto") else ""
            lineas_ra.append(f"• {corto}: {r_info.get('total_detectados', 0)} ({desglose}){auto_tag}")

        enviar_ntfy(
            titulo="Robot ULagos RA-AI OK",
            mensaje="\n".join(lineas_ra),
            click_url=url_lista_completa,
            acciones=[
                ("Lista completa", url_lista_completa),
                ("Ir a Moodle", "https://www.ulagosvirtual.cl/my/"),
                ("Super Hub", "https://app-context-extractor-cl8x5kwfdodzvmx7m3vean.streamlit.app/"),
            ],
        )


def recolectar_recursos_pagina(
    soup: BeautifulSoup,
    url_base: str,
    modulo_default: str,
    ubicacion_default: str,
    links_recurso: dict,
    links_carpetas: dict,
):
    """Registra recursos y carpetas encontrados en una página/sección junto con su módulo."""
    for a in soup.find_all("a", href=True):
        href = a["href"]
        href_abs = urljoin(url_base, href)

        if any(k in href for k in ("resource/view.php", "pluginfile.php", "url/view.php")):
            if href_abs not in links_recurso:
                modulo = obtener_modulo_de_enlace(a, fallback=modulo_default)
                links_recurso[href_abs] = {
                    "modulo": modulo,
                    "ubicacion": ubicacion_default,
                    "url_moodle": url_base,
                }
        elif "folder/view.php" in href:
            if href_abs not in links_carpetas:
                modulo = obtener_modulo_de_enlace(a, fallback=modulo_default)
                nombre_link = limpiar_texto_ui(a.get_text(" ", strip=True), max_len=65)
                links_carpetas[href_abs] = {
                    "modulo": modulo,
                    "nombre_link": nombre_link,
                    "url_seccion": url_base,
                }


def main():
    usuario = os.environ.get("MOODLE_USER", "").strip()
    clave = os.environ.get("MOODLE_PASS", "").strip()
    dominio = os.environ.get("MOODLE_DOMAIN", "@alumnos.ulagos.cl").strip() or "@alumnos.ulagos.cl"
    gh_pat = os.environ.get("GH_PAT_SYNC", "").strip()
    gh_owner = os.environ.get("GH_OWNER", "mauriciovargas1516-ux").strip()
    carpeta_dest = os.environ.get("CARPETA_DESTINO_REPO", "apuntes_moodle").strip() or "apuntes_moodle"

    ahora_utc = datetime.now(timezone.utc)
    ahora_cl = ahora_utc - timedelta(hours=3)

    reporte = {
        "fecha_utc": ahora_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "fecha_chile": ahora_cl.strftime("%Y-%m-%d %H:%M Chile"),
        "estado": "EN_PROCESO",
        "carpeta_destino": carpeta_dest,
        "push_multirepo_activo": bool(gh_pat),
        "resumen": {
            "cursos_revisados": 0,
            "nuevos_subidos": 0,
            "actualizados": 0,
            "sin_cambios": 0,
            "ignorados": 0,
            "errores": 0,
        },
        "repos": {},
        "novedades": [],
        "novedades_detalle": [],
        "avisos_texto": [],
        "textos_cursos": {},
        "nota": "",
    }

    prev_textos_cursos = {}
    if os.path.exists("ultimo_sync.json"):
        try:
            with open("ultimo_sync.json", "r", encoding="utf-8") as _fp_prev:
                prev_textos_cursos = json.load(_fp_prev).get("textos_cursos", {}) or {}
        except Exception:
            prev_textos_cursos = {}

    if not usuario or not clave:
        reporte["estado"] = "ERROR_CONFIG"
        reporte["nota"] = "Faltan secrets MOODLE_USER o MOODLE_PASS en GitHub Actions."
        with open("ultimo_sync.json", "w", encoding="utf-8") as f:
            json.dump(reporte, f, ensure_ascii=False, indent=2)
        print(reporte["nota"])
        sys.exit(1)

    print(f"[{reporte['fecha_chile']}] Iniciando Robot Moodle ULagos Virtual...")
    try:
        sesion, html_dash = iniciar_sesion_moodle(usuario, dominio, clave)
    except Exception as e:
        reporte["estado"] = "ERROR_LOGIN"
        reporte["nota"] = str(e)
        with open("ultimo_sync.json", "w", encoding="utf-8") as f:
            json.dump(reporte, f, ensure_ascii=False, indent=2)
        print(f"Fallo de login: {e}")
        enviar_ntfy(
            "Error en Robot ULagos",
            f"Falló el login en Moodle: {str(e)[:140]}",
            prioridad="high",
            click_url="https://www.ulagosvirtual.cl/login/index.php",
            acciones=[("Abrir ULagos Virtual", "https://www.ulagosvirtual.cl/login/index.php")],
        )
        sys.exit(1)

    soup_dash = BeautifulSoup(html_dash, "html.parser")
    cursos = {}
    for a in soup_dash.find_all("a", href=True):
        if "course/view.php?id=" in a["href"] and "section=" not in a["href"]:
            nombre = re.sub(r"\s+", " ", a.text.replace("Haga clic aquí para entrar al curso", "")).strip()
            if len(nombre) > 5 and nombre not in cursos.values():
                cursos[a["href"]] = nombre

    if not cursos:
        cursos["https://www.ulagosvirtual.cl/course/view.php?id=4056"] = "Gestión Tributaria para la Toma de Decisiones"

    gh_client = ClienteGitHubSync(gh_pat, gh_owner) if gh_pat else None
    if not gh_client:
        reporte["nota"] = "Ejecutado en modo lectura (falta secret GH_PAT_SYNC para subir a los repositorios de cada ramo)."
        print("AVISO:", reporte["nota"])

    for url_curso, nombre_curso in cursos.items():
        repo_dest = detectar_repo_destino(nombre_curso)
        reporte["resumen"]["cursos_revisados"] += 1
        print(f"\n>>> Curso: {nombre_curso} -> Repo destino: {repo_dest or '(sin mapeo)'}")

        try:
            html_curso = sesion.get(url_curso, verify=False, timeout=25).text
        except Exception as e:
            print(f"  [ERROR] No se pudo abrir el curso: {e}")
            reporte["resumen"]["errores"] += 1
            continue

        soup = BeautifulSoup(html_curso, "html.parser")
        modulo_inicial = detectar_pestana_activa(soup) or "General"

        # Radar de texto plano, fechas tachadas y links de Meet/Zoom
        clave_txt = repo_dest or nombre_curso
        lineas_txt, links_meet = extraer_bloques_texto_curso(soup, url_curso)
        reporte["textos_cursos"][clave_txt] = {
            "lineas": lineas_txt,
            "links_meet": links_meet,
        }
        prev_c = prev_textos_cursos.get(clave_txt)
        if prev_c is None:
            print(f"  [RADAR TEXTO] Baseline guardado ({len(lineas_txt)} lineas, {len(links_meet)} links).")
        else:
            prev_l_set = set(prev_c.get("lineas", []))
            prev_k_set = set(prev_c.get("links_meet", []))
            nuevas_l = [ln for ln in lineas_txt if ln not in prev_l_set]
            nuevos_k = [lk for lk in links_meet if lk not in prev_k_set]
            if nuevas_l or nuevos_k:
                es_urg = bool(nuevos_k) or any(_RE_TEXTO_URGENTE.search(ln) for ln in nuevas_l)
                reporte["avisos_texto"].append({
                    "repo": clave_txt,
                    "curso": nombre_curso,
                    "url_moodle": url_curso,
                    "nuevas_lineas": nuevas_l[:12],
                    "nuevos_links": nuevos_k[:4],
                    "es_urgente": es_urg,
                })
                print(f"  [AVISO TEXTO] {clave_txt}: +{len(nuevas_l)} linea(s), +{len(nuevos_k)} link(s) Meet/Zoom.")

        links_recurso = {}
        links_carpetas = {}

        recolectar_recursos_pagina(
            soup=soup,
            url_base=url_curso,
            modulo_default=modulo_inicial,
            ubicacion_default="Sección del curso",
            links_recurso=links_recurso,
            links_carpetas=links_carpetas,
        )

        # Recorrer pestañas / secciones secundarias del curso
        links_pestanas = extraer_pestanas_curso(url_curso, soup)
        for sec_url, titulo_pestana in links_pestanas:
            try:
                r_s = sesion.get(sec_url, verify=False, timeout=20)
                soup_sec = BeautifulSoup(r_s.text, "html.parser")
                modulo_sec = titulo_pestana or detectar_pestana_activa(soup_sec) or "Módulo del curso"
                recolectar_recursos_pagina(
                    soup=soup_sec,
                    url_base=sec_url,
                    modulo_default=modulo_sec,
                    ubicacion_default="Pestaña del curso",
                    links_recurso=links_recurso,
                    links_carpetas=links_carpetas,
                )
            except Exception:
                pass

        # Recorrer carpetas encontradas tanto en la portada como dentro de pestañas
        for carp_url, meta_carp in sorted(links_carpetas.items()):
            try:
                r_c = sesion.get(carp_url, verify=False, timeout=20)
                soup_carp = BeautifulSoup(r_c.text, "html.parser")
                nombre_carpeta = extraer_nombre_carpeta(soup_carp, fallback=meta_carp.get("nombre_link", ""))
                for a in soup_carp.find_all("a", href=True):
                    if "pluginfile.php" in a["href"] and "forcedownload=1" in a["href"]:
                        l_full = urljoin(carp_url, a["href"]).split("?")[0]
                        links_recurso[l_full] = {
                            "modulo": meta_carp.get("modulo") or "General",
                            "ubicacion": f'Carpeta "{nombre_carpeta}"',
                            "url_moodle": carp_url,
                        }
            except Exception:
                pass

        info_repo = reporte["repos"].setdefault(
            repo_dest or nombre_curso,
            {
                "curso": nombre_curso,
                "total_detectados": 0,
                "nuevos": 0,
                "actualizados": 0,
                "sin_cambios": 0,
                "resumen_ra": {},
                "programa_ra_auto": {},
                "archivos": [],
                "archivos_detalle": [],
            },
        )

        items_descargados = []
        vistos_en_curso = set()
        for idx_l, (link, meta_recurso) in enumerate(sorted(links_recurso.items()), start=1):
            est, nom, data = descargar_recurso_memoria(sesion, link, idx_l)
            if est != "ok" or not nom or data is None:
                reporte["resumen"]["ignorados"] += 1
                continue
            if nom in vistos_en_curso:
                continue
            vistos_en_curso.add(nom)
            meta_pdf = analizar_pdf_en_memoria(nom, data)
            items_descargados.append({
                "nom": nom,
                "data": data,
                "meta_recurso": meta_recurso,
                "meta_pdf": meta_pdf,
            })

        perfil_programa = aprender_ra_desde_programas(items_descargados)
        if perfil_programa:
            info_repo["programa_ra_auto"] = {k: v[:10] for k, v in sorted(perfil_programa.items())}
            print(f"  [AUTO-PROGRAMA] Perfil RA aprendido del curso: {list(sorted(perfil_programa.keys()))}")

        for item_c in items_descargados:
            nom = item_c["nom"]
            data = item_c["data"]
            meta_recurso = item_c["meta_recurso"]
            meta_pdf = item_c["meta_pdf"]

            modulo = meta_recurso.get("modulo") or "General"
            ubicacion = meta_recurso.get("ubicacion") or "Sección del curso"
            url_moodle = meta_recurso.get("url_moodle") or url_curso
            ra_etq, ra_motivo = clasificar_ra_con_capa4(
                repo_dest or nombre_curso,
                nom,
                modulo,
                ubicacion,
                meta_pdf,
                perfil_programa,
            )
            tam_txt = _formatear_tamano(len(data))
            pags = meta_pdf.get("paginas")
            tit_det = meta_pdf.get("titulo_pdf") or ""

            info_repo["total_detectados"] += 1
            info_repo["archivos"].append(nom)
            info_repo["resumen_ra"][ra_etq] = info_repo["resumen_ra"].get(ra_etq, 0) + 1
            info_repo["archivos_detalle"].append({
                "archivo": nom,
                "ra": ra_etq,
                "ra_motivo": ra_motivo,
                "modulo": modulo,
                "ubicacion": ubicacion,
                "paginas": pags,
                "tamano": tam_txt,
                "titulo_detectado": tit_det,
                "url_moodle": url_moodle,
                "ruta_repo": f"{carpeta_dest}/{nom}",
            })

            if gh_client and repo_dest:
                res_up = gh_client.subir_si_cambio(repo_dest, carpeta_dest, nom, data)
                if res_up in ("nuevo", "actualizado"):
                    etiqueta = "[NUEVO]" if res_up == "nuevo" else "[ACTUALIZADO]"
                    if res_up == "nuevo":
                        reporte["resumen"]["nuevos_subidos"] += 1
                        info_repo["nuevos"] += 1
                    else:
                        reporte["resumen"]["actualizados"] += 1
                        info_repo["actualizados"] += 1

                    ruta_repo = f"{carpeta_dest}/{nom}"
                    reporte["novedades"].append(f"{etiqueta} [{ra_etq}] {repo_dest}/{ruta_repo}")
                    reporte["novedades_detalle"].append({
                        "etiqueta": etiqueta,
                        "ra": ra_etq,
                        "ra_motivo": ra_motivo,
                        "repo": repo_dest,
                        "curso": nombre_curso,
                        "modulo": modulo,
                        "ubicacion": ubicacion,
                        "archivo": nom,
                        "paginas": pags,
                        "tamano_txt": tam_txt,
                        "titulo_detectado": tit_det,
                        "ruta_repo": ruta_repo,
                        "url_moodle": url_moodle,
                    })
                    print(f"  {etiqueta} [{ra_etq}|{ra_motivo}] {repo_dest}/{ruta_repo} ({tam_txt})")
                elif res_up == "sin_cambios":
                    reporte["resumen"]["sin_cambios"] += 1
                    info_repo["sin_cambios"] += 1
                else:
                    reporte["resumen"]["errores"] += 1

        if gh_client and repo_dest and info_repo["archivos_detalle"]:
            detalle_ord = sorted(info_repo["archivos_detalle"], key=lambda x: (x["ra"], x["archivo"].lower()))
            por_ra = {}
            for item_d in detalle_ord:
                por_ra.setdefault(item_d["ra"], []).append(item_d["archivo"])
            indice_payload = {
                "repo": repo_dest,
                "curso": nombre_curso,
                "carpeta": carpeta_dest,
                "total_archivos": len(detalle_ord),
                "resumen_ra": dict(sorted(info_repo["resumen_ra"].items())),
                "programa_ra_auto": info_repo.get("programa_ra_auto", {}),
                "por_ra": por_ra,
                "archivos": detalle_ord,
            }
            bytes_idx = (json.dumps(indice_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            est_idx = gh_client.subir_si_cambio(repo_dest, carpeta_dest, "INDICE_RA.json", bytes_idx)
            print(f"  [INDICE_RA] {repo_dest}/{carpeta_dest}/INDICE_RA.json -> {est_idx}")

    reporte["estado"] = "OK"
    with open("ultimo_sync.json", "w", encoding="utf-8") as f:
        json.dump(reporte, f, ensure_ascii=False, indent=2)

    if gh_client:
        try:
            md_txt = construir_resumen_markdown(reporte, gh_owner)
            est_md = subir_archivo_raiz_repo(gh_client, "github-context-extractor", "RESUMEN_ULAGOS.md", md_txt.encode("utf-8"))
            print(f"  [RESUMEN MD] github-context-extractor/RESUMEN_ULAGOS.md -> {est_md}")
        except Exception as _ex_md:
            print(f"  [RESUMEN MD] Error: {_ex_md}")

    notificar_novedades_ntfy(reporte, gh_owner)
    notificar_avisos_texto_ntfy(reporte)

    print("\n=== RESUMEN ROBOT MOODLE ===")
    print(json.dumps(reporte["resumen"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
