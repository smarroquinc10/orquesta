#!/usr/bin/env python3
"""orquesta: enrutador multi-proveedor de modelos de lenguaje con cadenas de
respaldo, control de gasto y procesamiento por lotes. Un solo archivo, sin
dependencias fuera de la biblioteca estandar de Python.

Uso:
    python orquesta.py --role revision --prompt "texto" --max-tokens 30000
    python orquesta.py --provider deepseek,glm --prompt "texto" --file src/main.py
    python orquesta.py --role documento --esfuerzo alto --file informe.pdf --prompt "resume"
    Roles: revision, resumen, extraccion, contexto, documento, hechos,
    alterno, rapido. Cada rol prueba proveedores en orden hasta que uno responda.

Volumen y control:
    python orquesta.py --batch "docs/**/*.txt" --provider deepseek,kimi --prompt "..."
    python orquesta.py --costs --dias 30
    python orquesta.py --list       # estado de claves (nunca su valor)
    python orquesta.py --doctor     # llamada real a cada proveedor

Las claves se leen de variables de entorno y, como respaldo, del archivo
.env junto a este script. NUNCA se imprimen, registran ni escriben.
El registro orquesta_log.jsonl guarda metadatos de cada llamada, jamas el
contenido del prompt ni de la respuesta.
"""

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

for _flujo in (sys.stdout, sys.stderr):
    try:
        _flujo.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

TIMEOUT = 300
BASE_DIR = Path(__file__).parent


def _carpeta_datos():
    """Carpeta del registro: junto al script si se ejecuta desde el repo; en la
    carpeta de datos del usuario si se instalo como paquete."""
    if (BASE_DIR / ".git").exists() or (BASE_DIR / ".env").exists():
        return BASE_DIR
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "orquesta"


def _ruta_env():
    """El .env se lee de un lugar fijo, nunca de la carpeta actual: un .env
    plantado en un directorio ajeno podria cambiar proyecto, modelos o rutas.
    Orden: ORQUESTA_ENV_FILE explicito, junto al script, carpeta de datos."""
    explicito = os.environ.get("ORQUESTA_ENV_FILE")
    if explicito:
        return Path(explicito)
    if (BASE_DIR / ".env").exists():
        return BASE_DIR / ".env"
    return _carpeta_datos() / ".env"


ENV_FILE = _ruta_env()
LOG_FILE = Path(os.environ.get("ORQUESTA_LOG_FILE") or (_carpeta_datos() / "orquesta_log.jsonl"))
_LOG_LOCK = threading.Lock()
USER_AGENT = os.environ.get("ORQUESTA_USER_AGENT", "orquesta/1.0")


def load_env_file(path=ENV_FILE):
    """Carga del .env solo las variables de orquesta (VARIABLES_PROPIAS y
    ORQUESTA_*), sin sobrescribir variables de entorno reales."""
    texto = None
    try:
        crudo = path.read_bytes()
    except OSError:
        return
    for cod in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "latin-1"):
        try:
            cand = crudo.decode(cod)
        except (UnicodeDecodeError, LookupError):
            continue
        if "=" in cand and "\x00" not in cand:
            texto = cand
            if cod != "utf-8-sig":
                print(f"[aviso] {path.name} esta en {cod}, no en UTF-8. Se leyo "
                      f"igual, pero conviene reguardarlo como UTF-8.",
                      file=sys.stderr)
            break
    if texto is None:
        print(f"[aviso] no se pudo decodificar {path.name}; las claves de ese "
              f"archivo NO se cargaron.", file=sys.stderr)
        return
    for linea in texto.splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, _, valor = linea.partition("=")
        clave, valor = clave.strip(), valor.strip().strip("'\"")
        if (clave and valor and not os.environ.get(clave)
                and (clave in VARIABLES_PROPIAS or clave.startswith("ORQUESTA_"))):
            os.environ[clave] = valor


def load_env_registro():
    """Completa con las variables de usuario de Windows (HKCU\\Environment).

    Un proceso hereda el entorno de cuando arranco: una clave guardada con
    setx DESPUES de abrir la sesion no se ve. Solo lee las variables que usa
    orquesta (VARIABLES_PROPIAS) y nunca sobrescribe una ya presente.
    """
    if os.name != "nt":
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            i = 0
            while True:
                try:
                    nombre, valor, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                i += 1
                if (nombre in VARIABLES_PROPIAS
                        and isinstance(valor, str) and valor
                        and not os.environ.get(nombre)):
                    os.environ[nombre] = valor
    except OSError:
        pass


VARIABLES_PROPIAS = {
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY",
    "MOONSHOT_API_KEY", "ZAI_API_KEY", "XAI_API_KEY", "MISTRAL_API_KEY",
    "PERPLEXITY_API_KEY", "GROQ_API_KEY", "GEMINI_AUTH", "GEMINI_PROJECT_ID",
    "GOOGLE_CLOUD_PROJECT", "GEMINI_LOCATION",
}

load_env_file()
load_env_registro()


PROVIDERS = {
    "claude": {
        "env": "ANTHROPIC_API_KEY",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-5-5",
        "style": "anthropic",
        "rol": "coordinacion, decisiones y ejecucion principal",
    },
    "gemini": {
        "env": "GEMINI_API_KEY",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-3.8-flash",
        "style": "openai",
        "rol": "documentos largos, PDFs, contexto masivo, multimodal",
    },
    "codex": {
        "env": "",
        "model": "auto",
        "style": "cli",
        "timeout": 1200,
        "rol": "revision de codigo y razonamiento (Codex CLI con la cuenta del usuario)",
    },
    "openai": {
        "env": "OPENAI_API_KEY",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-6.2-sol",
        "style": "openai",
        "api_nueva_openai": True,
        "timeout": 900,
        "rol": "modelos de OpenAI por API",
    },
    "deepseek": {
        "env": "DEEPSEEK_API_KEY",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "style": "openai",
        "rol": "resumenes, clasificacion, extraccion, volumen y bajo costo",
    },
    "kimi": {
        "env": "MOONSHOT_API_KEY",
        "base_url": "https://api.moonshot.ai/v1",
        "model": "kimi-k3.1-pro",
        "style": "openai",
        "rol": "segunda lectura de contexto extenso",
    },
    "glm": {
        "env": "ZAI_API_KEY",
        "base_url": "https://api.z.ai/api/paas/v4/",
        "model": "glm-5.3",
        "style": "openai",
        "rol": "revision de codigo y tareas agentivas de ingenieria",
    },
    "grok": {
        "env": "XAI_API_KEY",
        "base_url": "https://api.x.ai/v1",
        "model": "grok-4.7",
        "style": "openai",
        "timeout": 900,
        "rol": "perspectiva alternativa o temas recientes",
    },
    "mistral": {
        "env": "MISTRAL_API_KEY",
        "base_url": "https://api.mistral.ai/v1",
        "model": "mistral-large-4",
        "style": "openai",
        "rol": "fabricante europeo: tercera familia para contraste y respaldo",
    },
    "sonar": {
        "env": "PERPLEXITY_API_KEY",
        "base_url": "https://api.perplexity.ai",
        "model": "sonar-pro",
        "style": "openai",
        "rol": "hechos actuales con fuentes verificables",
    },
    "groq": {
        "env": "GROQ_API_KEY",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "style": "openai",
        "rol": "inferencia de latencia minima",
    },
}


def _gemini_modo():
    """'apikey' o 'adc'. GEMINI_AUTH manda; si no esta, se usa la clave de API
    cuando hay GEMINI_API_KEY y no hay proyecto de Google Cloud."""
    modo = (os.environ.get("GEMINI_AUTH") or "").strip().lower()
    if modo in ("apikey", "adc"):
        return modo
    proyecto = os.environ.get("GEMINI_PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT")
    return "apikey" if os.environ.get("GEMINI_API_KEY") and not proyecto else "adc"


class AskError(Exception):
    """Fallo controlado. El mensaje NUNCA contiene valores de claves."""


def disponible(nombre):
    """Un proveedor esta disponible si tiene credencial utilizable.

    Gemini admite dos vias: clave de API (GEMINI_API_KEY) o Vertex AI con
    OAuth (GEMINI_PROJECT_ID y gcloud). Ver _gemini_modo().
    """
    cfg = PROVIDERS.get(nombre)
    if not cfg:
        return False
    if nombre == "codex":
        return bool(_ejecutable_confiable("codex"))
    if nombre == "gemini":
        if _gemini_modo() == "apikey":
            return bool(os.environ.get(cfg["env"]))
        return bool(os.environ.get("GEMINI_PROJECT_ID")
                    or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    return bool(os.environ.get(cfg["env"]))


import re

PATRONES_PII = [
    ("cedula con puntos",
     re.compile(r"\b\d{1,3}(?:\.\d{3}){2,3}\b")),
    ("cedula / NIT",
     re.compile(r"(?i)\b(?:c\.?c\.?|cedula|cédula|nit|t\.?i\.?)\s*[:.#]?\s*"
                r"\d{6,12}\b")),
    ("correo electronico",
     re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")),
    ("telefono colombiano",
     re.compile(r"(?:\+?57[\s-]?)?\b3\d{2}[\s-]?\d{3}[\s-]?\d{4}\b")),
]

GUARDIA_ACTIVA = os.environ.get("ORQUESTA_GUARDIA") == "1"


def detectar_pii(texto):
    """Devuelve [(etiqueta, cuantos, ejemplo_enmascarado), ...]."""
    hallazgos = []
    for etiqueta, patron in PATRONES_PII:
        encontrados = patron.findall(texto)
        if encontrados:
            m = str(encontrados[0])
            muestra = m[:3] + "*" * max(0, len(m) - 5) + m[-2:] if len(m) > 5 else "***"
            hallazgos.append((etiqueta, len(encontrados), muestra))
    return hallazgos


def guardia_pii(texto, proveedores, permitir=False):
    """Avisa si hay datos personales. DESACTIVADO por defecto.

    Se activa con --guardia o ORQUESTA_GUARDIA=1. Util cuando se trabaja con
    documentos que pueden contener datos personales.
    """
    if not permitir:
        return
    hallazgos = detectar_pii(texto)
    if not hallazgos:
        return
    externos = sorted(set(proveedores))
    print("\n" + "!" * 70, file=sys.stderr)
    print("POSIBLES DATOS PERSONALES EN EL TEXTO A ENVIAR", file=sys.stderr)
    for etiqueta, n, muestra in hallazgos:
        print(f"  - {etiqueta}: {n} coincidencia(s), ej. {muestra}", file=sys.stderr)
    if externos:
        print(f"  Destino: {', '.join(externos)}", file=sys.stderr)
    print("Aviso unicamente: el envio continua.\n", file=sys.stderr)


ROLES = {
    "revision":  ["codex", "claude", "openai", "glm", "deepseek", "grok", "kimi", "mistral"],
    "resumen":   ["claude", "openai", "deepseek", "gemini", "kimi", "glm"],
    "extraccion": ["claude", "openai", "deepseek", "gemini", "glm"],
    "contexto":  ["gemini", "claude", "kimi", "deepseek", "glm"],
    "documento": ["gemini", "claude", "openai", "deepseek", "kimi"],
    "hechos":    ["sonar", "grok", "gemini", "claude", "deepseek"],
    "alterno":   ["grok", "codex", "openai", "claude", "deepseek", "glm", "kimi", "mistral"],
    "rapido":    ["groq", "claude", "openai", "deepseek", "glm"],
}

for _rol in list(ROLES):
    _orden = os.environ.get(f"ORQUESTA_ROL_{_rol.upper()}", "")
    if _orden.strip():
        ROLES[_rol] = [n.strip().lower() for n in _orden.split(",") if n.strip()]

_ROL_ACTUAL = None
_EN_CADENA = False

ESFUERZO_PENSAR = {"bajo": "low", "medio": None, "alto": "high", "max": "max"}
MODELO_POR_ESFUERZO = {
    ("gemini", "bajo"): "gemini-3.8-flash",
    ("gemini", "alto"): "gemini-4-argon",
    ("gemini", "max"):  "gemini-4-carbon",
    ("deepseek", "bajo"): "deepseek-flash",
    ("deepseek", "alto"): "deepseek-v4-pro",
    ("deepseek", "max"):  "deepseek-v4-pro",
    ("kimi", "bajo"): "kimi-k3",
    ("kimi", "alto"): "kimi-k3.1-pro",
    ("kimi", "max"):  "kimi-k3.1-pro",
    ("groq", "bajo"): "openai/gpt-oss-20b",
    ("groq", "alto"): "openai/gpt-oss-120b",
    ("groq", "max"):  "openai/gpt-oss-120b",
    ("openai", "bajo"): "gpt-6-luna",
    ("openai", "alto"): "gpt-6.2-sol",
    ("openai", "max"):  "gpt-6.2-astra",
    ("codex", "alto"): "gpt-6-astra",
    ("codex", "max"):  "gpt-6-astra",
    ("claude", "bajo"): "claude-haiku-5-5",
    ("claude", "alto"): "claude-sonnet-5-5",
    ("claude", "max"):  "claude-fable-5-2",
}

MODELO_POR_ROL = {
    ("codex", "revision"): "gpt-6-astra",
    ("openai", "revision"):   "gpt-6.2-astra",
    ("openai", "alterno"):    "gpt-6.2-astra",
    ("openai", "resumen"):    "gpt-6-luna",
    ("openai", "extraccion"): "gpt-6-luna",
    ("openai", "rapido"):     "gpt-6-luna",
    ("gemini", "resumen"):    "gemini-4-hydrogen",
    ("gemini", "extraccion"): "gemini-4-hydrogen",
    ("gemini", "documento"): "gemini-4-argon",
    ("gemini", "contexto"):  "gemini-4-argon",
    ("claude", "resumen"):    "claude-haiku-5-5",
    ("claude", "extraccion"): "claude-haiku-5-5",
    ("claude", "hechos"):     "claude-haiku-5-5",
    ("claude", "documento"):  "claude-sonnet-5-5",
    ("claude", "rapido"):     "claude-haiku-5-5",
    ("deepseek", "revision"):  "deepseek-v4-pro",
    ("deepseek", "contexto"):  "deepseek-v4-pro",
    ("deepseek", "documento"): "deepseek-v4-pro",
    ("deepseek", "alterno"):   "deepseek-v4-pro",
    ("groq", "rapido"): "openai/gpt-oss-20b",
}

MIN_TOKENS_RAZONAMIENTO = 8000
PISO_TOKENS = {"glm": 16000, "kimi": 16000, "mistral": 16000, "grok": 16000,
               "groq": 16000, "gemini": 16000, "deepseek": 8000,
               "sonar": 8000, "codex": 0, "openai": 16000}
TECHO_REINTENTO = 64000

CONSOLAS = {
    "claude":   "https://console.anthropic.com/settings/billing",
    "gemini":   "https://aistudio.google.com/apikey",
    "deepseek": "https://platform.deepseek.com/top_up",
    "kimi":     "https://platform.moonshot.ai/console/account",
    "glm":      "https://z.ai/manage-apikey/apikey-list",
    "grok":     "https://console.x.ai/",
    "mistral":  "https://console.mistral.ai/api-keys",
    "sonar":    "https://www.perplexity.ai/account/api/group",
    "groq":     "https://console.groq.com/keys",
    "openai":   "https://platform.openai.com/settings/organization/billing",
}


def diagnosticar(mensaje, proveedor=None):
    """Traduce un error de API a una accion concreta para el usuario.

    Convierte respuestas HTTP opacas en instrucciones: reponer saldo, regenerar
    clave, corregir el modelo o subir el presupuesto de tokens.
    """
    m = mensaje.lower()
    consola = CONSOLAS.get(proveedor or "", "")
    donde = f" -> {consola}" if consola else ""

    if "scope" in m or "access_token_scope_insufficient" in m:
        return ("ALCANCE OAUTH INSUFICIENTE: vuelve a autenticar pidiendo el "
                "permiso de Gemini -> gcloud auth application-default login "
                "--scopes=https://www.googleapis.com/auth/cloud-platform,"
                "https://www.googleapis.com/auth/generative-language.retriever")
    if any(t in m for t in ("credit", "credito", "balance",
                            "insufficient_quota", "insufficient balance",
                            "insufficient funds", "no tienes saldo",
                            "arrears", "licenses yet")):
        return f"SALDO AGOTADO: hay que recargar la cuenta{donde}"
    if any(t in m for t in ("payment method", "billing page", "metodo de pago",
                            "payment required")) or "402" in m:
        return f"FALTA METODO DE PAGO: registra una tarjeta{donde}"
    if "429" in m or "rate limit" in m or "too many requests" in m:
        return (f"LIMITE DE PETICIONES: espera unos segundos, reduce la "
                f"concurrencia, o sube el plan{donde}")
    if "401" in m or "unauthenticated" in m or "invalid api key" in m \
            or "invalid_api_key" in m:
        return f"CLAVE INVALIDA O EXPIRADA: regenerala y actualiza el .env{donde}"
    if "403" in m or "permission" in m or "forbidden" in m:
        return (f"ACCESO DENEGADO: clave sin permisos, cuenta suspendida o "
                f"region bloqueada{donde}")
    if "404" in m and ("model" in m or "not found the model" in m):
        return ("MODELO INEXISTENTE: corrige el nombre con --model o fija "
                "ORQUESTA_MODEL_<PROVEEDOR> en el .env")
    if "respuesta vacia" in m or "finish_reason=length" in m:
        return ("PRESUPUESTO INSUFICIENTE: modelo de razonamiento sin tokens "
                "para responder. Sube --max-tokens o usa --no-thinking")
    if "falta configurar" in m:
        return f"CLAVE AUSENTE: agregala al .env{donde}"
    if "error de red" in m or "timed out" in m or "timeout" in m:
        return "RED: sin conexion o el proveedor no responde. Reintenta"
    return ""


def redactar(texto):
    """Ultima linea de defensa: elimina de un texto cualquier valor de clave.

    Los cuerpos de error HTTP y los mensajes de los SDK pueden llegar a incluir
    la credencial enviada. Antes de mostrar o registrar cualquier texto, se
    sustituye todo valor conocido por [REDACTADO].
    """
    s = str(texto)
    secretos = set()
    for cfg in PROVIDERS.values():
        secretos.add(os.environ.get(cfg["env"]))

    try:
        _c = json.loads(_ruta_cache_token().read_text(encoding="utf-8"))
        if _c.get("token"):
            secretos.add(_c["token"])
    except (OSError, ValueError, KeyError):
        pass

    variantes = set()
    for v in secretos:
        if v and len(v) >= 8:
            variantes.update({v,
                              urllib.parse.quote(v, safe=""),
                              urllib.parse.quote_plus(v)})

    for v in sorted(variantes, key=len, reverse=True):
        if v in s:
            s = s.replace(v, "[REDACTADO]")
    return s


def _racha_de_fallos(provider, n=3, ventana_s=3600):
    """Cierto si las ultimas n llamadas del proveedor, en la ultima hora,
    fallaron todas. Lee solo la cola del registro: barato y sin estado nuevo."""
    try:
        with open(LOG_FILE, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 200_000))
            cola = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return False
    corte = datetime.now(timezone.utc).timestamp() - ventana_s
    ultimas = []
    for linea in reversed(cola):
        try:
            f = json.loads(linea)
        except ValueError:
            continue
        if f.get("provider") != provider:
            continue
        try:
            if datetime.fromisoformat(f["ts"]).timestamp() < corte:
                break
        except (KeyError, ValueError):
            continue
        ultimas.append(bool(f.get("ok")))
        if len(ultimas) == n:
            break
    return len(ultimas) == n and not any(ultimas)


def _resumen_error(error):
    """Clase del error para el registro, sin cuerpos remotos.

    Los cuerpos de error y el JSON de respuesta pueden repetir parte del
    prompt. Al registro solo pasa el codigo HTTP o el tipo de fallo y el
    diagnostico, nunca el contenido devuelto por el proveedor.
    """
    texto = redactar(error)
    m = re.match(r"\s*(HTTP \d{3})", texto)
    clase = m.group(1) if m else texto.split(":", 1)[0][:80]
    diag = diagnosticar(texto)
    return f"{clase} | {diag.split(':', 1)[0]}" if diag else clase


def log_call(provider, model, ok, usage=None, error=None, prompt=None, ms=None):
    """Escribe una linea en orquesta_log.jsonl.

    Del prompt solo se guarda un hash truncado y su longitud, nunca el texto.
    Nunca se escribe el valor de una clave.
    """
    fila = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "provider": provider,
        "model": model,
        "ok": bool(ok),
        "latency_ms": ms,
        "usage": usage or {},
        "streaming": bool((usage or {}).get("streaming", False)),
        "reasoning_bytes": (usage or {}).get("reasoning_bytes", 0),
    }
    if _ROL_ACTUAL:
        fila["role"] = _ROL_ACTUAL
    if prompt is not None:
        fila["prompt_sha256_12"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        fila["prompt_chars"] = len(prompt)
    if error:
        fila["error"] = _resumen_error(error)
    linea = (json.dumps(fila, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with _LOG_LOCK:
            _escribir_con_candado(linea)
    except OSError:
        pass


def _escribir_con_candado(linea):
    """Anade una linea al log serializando tambien entre PROCESOS.

    En Windows O_APPEND no basta: con varios procesos escribiendo a la vez se
    pierden y entrelazan lineas . Se toma un candado
    exclusivo sobre un archivo .lock aparte y solo entonces se escribe.
    """
    ruta_lock = str(LOG_FILE) + ".lock"
    lf = None
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        lf = os.open(ruta_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(lf, 0, os.SEEK_SET)
                msvcrt.locking(lf, msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lf, fcntl.LOCK_EX)
        except (OSError, ImportError):
            pass
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, linea)
        finally:
            os.close(fd)
    finally:
        if lf is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(lf, 0, os.SEEK_SET)
                    msvcrt.locking(lf, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            os.close(lf)


class _SinRedireccion(urllib.request.HTTPRedirectHandler):
    """Bloquea redirecciones que cambien de host.

    urllib reenvia las cabeceras Authorization y apikey al destino de un 301/302.
    Si un proveedor cambia de dominio o sufre secuestro de DNS, la clave viajaria
    a un tercero. Ninguna de estas APIs redirige en operacion normal, asi que
    cortar es seguro. 
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        o = urllib.parse.urlsplit(req.full_url)
        d = urllib.parse.urlsplit(newurl)
        origen, destino = o.netloc, d.netloc
        if origen != destino or (o.scheme == "https" and d.scheme != "https"):
            sensibles = ("authorization", "x-api-key", "apikey",
                         "x-goog-api-key")
            lleva_credencial = any(
                h.lower() in sensibles for h in list(req.headers)
                + list(getattr(req, "unredirected_hdrs", {})))
            if lleva_credencial:
                raise AskError(
                    f"redireccion bloqueada por seguridad: {origen} -> "
                    f"{destino} ({d.scheme}). No se reenvian credenciales "
                    f"a otro host ni por HTTP.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SinRedireccion)


def _post(url, payload, headers, timeout=None):
    data = json.dumps(payload).encode("utf-8")
    headers = {"user-agent": USER_AGENT, **headers}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout or TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = redactar(exc.read().decode("utf-8", "replace"))[:600]
        raise AskError(f"HTTP {exc.code}: {body}") from None
    except urllib.error.URLError as exc:
        raise AskError(f"error de red: {exc.reason}") from None
    except json.JSONDecodeError:
        raise AskError("respuesta no es JSON valido") from None
    except Exception as exc:
        raise AskError(f"transporte {type(exc).__name__}: "
                       f"{redactar(exc)[:200]}") from None


def _post_stream(url, payload, headers, cfg, vertex=False):
    """SSE incremental: limite de inactividad y plazo absoluto independientes."""
    import http.client
    idle = float(cfg.get("stream_idle_timeout", os.environ.get("ORQUESTA_STREAM_IDLE_TIMEOUT", 120)))
    total = float(cfg.get("stream_total_timeout", os.environ.get("ORQUESTA_STREAM_TOTAL_TIMEOUT", 1800)))
    deadline = time.monotonic() + total
    meta = {"streaming": True, "reasoning_bytes": 0}
    text, finish, usage, candidate = [], None, {}, {}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
        headers={"user-agent": USER_AGENT, "accept": "text/event-stream", **headers}, method="POST")

    def events(resp):
        buf, data = b"", []
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("tope total del flujo excedido")
            resp.fp.raw._sock.settimeout(min(idle, left))
            chunk = resp.read1(65536)
            if not chunk:
                raise ConnectionError("SSE desconectado antes del cierre final")
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if not line:
                    if data:
                        yield b"\n".join(data).decode("utf-8")
                        data = []
                elif line.startswith(b"data:"):
                    data.append(line[5:].lstrip(b" "))

    try:
        with _OPENER.open(req, timeout=min(idle, total)) as resp:
            for event in events(resp):
                if event.strip() == "[DONE]":
                    break
                out = json.loads(event)
                if out.get("error"):
                    raise AskError("error del proveedor a mitad del flujo SSE")
                if vertex:
                    usage = out.get("usageMetadata") or usage
                    for cand in out.get("candidates") or []:
                        if cand.get("index", 0) != 0:
                            continue
                        candidate.update({k: v for k, v in cand.items() if k != "content"})
                        for part in (cand.get("content") or {}).get("parts", []):
                            value = part.get("text", "")
                            if part.get("thought"):
                                meta["reasoning_bytes"] += len(value.encode("utf-8"))
                            else:
                                text.append(value)
                        finish = cand.get("finishReason") or finish
                    if finish:
                        break
                else:
                    usage = out.get("usage") or usage
                    for choice in out.get("choices") or []:
                        if choice.get("index", 0) != 0:
                            continue
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if isinstance(reasoning, list):
                            reasoning = "".join(b.get("text", "") for b in reasoning if isinstance(b, dict))
                        meta["reasoning_bytes"] += len(str(reasoning).encode("utf-8"))
                        content = delta.get("content") or ""
                        if isinstance(content, list):
                            for block in content:
                                if block.get("type") == "text":
                                    text.append(block.get("text", ""))
                                elif block.get("type") == "thinking":
                                    meta["reasoning_bytes"] += sum(len(b.get("text", "").encode("utf-8")) for b in block.get("thinking", []) if isinstance(b, dict))
                        else:
                            text.append(content)
                        finish = choice.get("finish_reason") or finish
        if not finish:
            raise AskError("SSE incompleto: falta finish_reason")
    except urllib.error.HTTPError as exc:
        body = exc.read(65536).decode("utf-8", "replace").lower()
        tags = " ".join(k for k in ("stream_options", "max_tokens", "thinking",
                                   "reasoning_effort", "1210") if k in body)
        err = AskError(f"HTTP {exc.code}: peticion streaming rechazada {tags}")
        err.usage = meta
        err.status = exc.code
        raise err from None
    except (TimeoutError, OSError, urllib.error.URLError, http.client.HTTPException) as exc:
        detail = "tope total excedido" if time.monotonic() >= deadline else f"inactividad de {idle:g}s o desconexion"
        err = AskError(f"transporte SSE {type(exc).__name__}: {detail}")
        err.transport = True
        err.usage = meta
        raise err from None
    except (ValueError, AskError) as exc:
        err = exc if isinstance(exc, AskError) else AskError("SSE contiene JSON invalido")
        err.usage = meta
        raise err from None
    if vertex:
        candidate["content"] = {"parts": [{"text": "".join(text)}]}
        return {"candidates": [candidate], "usageMetadata": usage, "_stream": meta}
    return {"choices": [{"message": {"content": "".join(text)}, "finish_reason": finish}],
            "usage": usage, "_stream": meta}


def _requerir(*nombres):
    """Devuelve los valores pedidos o falla nombrando SOLO las que faltan."""
    valores, faltantes = [], []
    for n in nombres:
        v = os.environ.get(n)
        valores.append(v) if v else faltantes.append(n)
    if faltantes:
        raise AskError(
            f"falta configurar {', '.join(faltantes)}: definela como variable "
            f"de entorno de usuario o agregala a {ENV_FILE.name}"
        )
    return valores


def _norm_usage(u):
    if not isinstance(u, dict):
        return {}
    return {
        "in": u.get("prompt_tokens", u.get("input_tokens")),
        "out": u.get("completion_tokens", u.get("output_tokens")),
        "total": u.get("total_tokens"),
    }


def _ejecutable_confiable(nombre):
    """Ruta absoluta de un ejecutable buscado SOLO en entradas absolutas del
    PATH, nunca en la carpeta actual ni en entradas vacias o relativas.
    Evita ejecutar un binario plantado en el directorio de trabajo.

    No usa shutil.which: en Windows este agrega la carpeta actual a la
    busqueda. Se recorre el PATH a mano y se rechaza todo lo que quede dentro
    de la carpeta actual, antes y despues de resolver enlaces."""
    cwd = Path.cwd().resolve()

    def dentro_de_cwd(p):
        try:
            return p.resolve().is_relative_to(cwd) or p.absolute().is_relative_to(cwd)
        except (OSError, ValueError):
            return True

    if os.name == "nt":
        extensiones = [e.lower() for e in os.environ.get(
            "PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        if os.path.splitext(nombre)[1].lower() in extensiones:
            extensiones = [""]
    else:
        extensiones = [""]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip().strip('"')
        if not d or not os.path.isabs(d) or dentro_de_cwd(Path(d)):
            continue
        for ext in extensiones:
            candidato = Path(d) / (nombre + ext)
            if not candidato.is_file() or dentro_de_cwd(candidato):
                continue
            if os.name != "nt" and not os.access(candidato, os.X_OK):
                continue
            return str(candidato.resolve())
    return None


def _ruta_cache_token():
    """Cache del token OAuth en la carpeta de cache del usuario, nunca en el repo.

    Desactivable con ORQUESTA_SIN_CACHE_TOKEN=1 (se pide un token en cada uso).
    """
    if os.name == "nt":
        raiz = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        raiz = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return raiz / "orquesta" / "adc_token.json"


def _token_adc():
    """Obtiene un token OAuth de las credenciales por defecto (gcloud).

    Requiere: gcloud auth application-default login
    """
    import subprocess
    cache = _ruta_cache_token()
    usar_cache = os.environ.get("ORQUESTA_SIN_CACHE_TOKEN") != "1"
    try:
        d = json.loads(cache.read_text(encoding="utf-8")) if usar_cache else {}
        if d.get("token") and time.time() < d.get("expira", 0):
            return d["token"]
    except (OSError, ValueError, KeyError):
        pass

    gcloud = _ejecutable_confiable("gcloud")
    if not gcloud:
        raise AskError("gcloud no esta instalado o no es confiable. Instala el "
                       "Google Cloud SDK o usa GEMINI_AUTH=apikey con GEMINI_API_KEY")
    base = ([os.environ.get("COMSPEC", "cmd.exe"), "/c", gcloud]
            if gcloud.lower().endswith((".cmd", ".bat")) else [gcloud])
    for cmd in (base + ["auth", "application-default", "print-access-token"],):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                               shell=False)
            tok = (r.stdout or "").strip()
            if r.returncode == 0 and tok:
                if not usar_cache:
                    return tok
                try:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump({"token": tok, "expira": time.time() + 2700}, fh)
                except OSError:
                    pass
                return tok
        except (OSError, subprocess.SubprocessError):
            continue
    raise AskError(
        "no hay credenciales ADC. Ejecuta en tu terminal:\n"
        "    gcloud auth application-default login\n"
        "y luego:\n"
        "    gcloud auth application-default set-quota-project <ID-DEL-PROYECTO>")


ADJUNTOS_BINARIOS = []
_TIPOS_BINARIOS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".webp": "image/webp", ".gif": "image/gif", ".pdf": "application/pdf",
                   ".mp4": "video/mp4", ".mov": "video/quicktime", ".m4a": "audio/mp4"}


def _call_gemini_adc(cfg, model, prompt, system, max_tokens, pensar=None, _reintento=False):
    try:
        return _call_gemini_adc_impl(cfg, model, prompt, system, max_tokens, pensar, _reintento)
    except AskError as exc:
        if not getattr(exc, "transport", False):
            raise
        if _reintento:
            exc.reintentable = False
            raise
        print(f"[{model}] transporte interrumpido; reintento streaming con razonamiento bajo", file=sys.stderr)
        try:
            return _call_gemini_adc_impl(cfg, model, prompt, system, max_tokens, "low", True)
        except AskError as retry:
            retry.reintentable = False
            raise


def _call_gemini_adc_impl(cfg, model, prompt, system, max_tokens, pensar=None,
                     _reintento=False):
    """Llama a Gemini por VERTEX AI con OAuth (ADC), no por clave de API.

    Por que Vertex y no generativelanguage.googleapis.com:
      - Las claves 'AQ.' que emite AI Studio son rechazadas ahi con 401
        ACCESS_TOKEN_TYPE_UNSUPPORTED (fallo abierto de Google desde junio 2026).
      - Ese host tampoco acepta OAuth: devuelve 403 ACCESS_TOKEN_SCOPE_INSUFFICIENT,
        y el alcance 'generative-language.retriever' que pediria es un permiso
        sensible que Google BLOQUEA para el cliente generico de gcloud.
      - Vertex AI si acepta el alcance estandar cloud-platform que ya concede
        'gcloud auth application-default login'. 

    Requiere: gcloud auth application-default login
              GEMINI_PROJECT_ID (o GOOGLE_CLOUD_PROJECT) con el ID del proyecto.
    """
    token = _token_adc()
    proyecto = (os.environ.get("GEMINI_PROJECT_ID")
                or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    if not proyecto:
        raise AskError(
            "falta GEMINI_PROJECT_ID (ID del proyecto de Google Cloud). "
            f"Agregalo a {ENV_FILE.name}")
    loc = os.environ.get("GEMINI_LOCATION", "global")
    if not re.fullmatch(r"[a-z0-9-]{1,40}", loc) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", model) \
            or not re.fullmatch(r"[a-z0-9-]{4,40}", proyecto):
        raise AskError("GEMINI_LOCATION, GEMINI_PROJECT_ID o el modelo tienen caracteres no validos")
    host = ("aiplatform.googleapis.com" if loc == "global"
            else f"{loc}-aiplatform.googleapis.com")
    url = (f"https://{host}/v1/projects/{proyecto}/locations/{loc}"
           f"/publishers/google/models/{model}:streamGenerateContent?alt=sse")
    import base64
    partes_usuario = [{"text": prompt}]
    for tipo, datos, _nombre in ADJUNTOS_BINARIOS:
        partes_usuario.append({"inlineData": {
            "mimeType": tipo, "data": base64.b64encode(datos).decode("ascii")}})
    if len(prompt) > 3_600_000:
        raise AskError("ENTRADA DEMASIADO GRANDE para Gemini (limite 1M de tokens, "
                       f"~{len(prompt) // 4:,} estimados): divide el texto o usa --batch")
    payload = {"contents": [{"role": "user", "parts": partes_usuario}],
               "generationConfig": {"maxOutputTokens": min(max_tokens, 65536)}}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    nivel = {"low": "LOW", "high": "HIGH", "max": "HIGH"}.get(pensar or "")
    if nivel and not model.startswith("gemini-2"):
        payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": nivel}
    cab = {"content-type": "application/json", "authorization": f"Bearer {token}"}
    try:
        out = _post_stream(url, payload, cab, cfg, vertex=True)
    except AskError as exc:
        if nivel and str(exc).startswith("HTTP 400") and "thinking" in str(exc).lower():
            payload["generationConfig"].pop("thinkingConfig", None)
            out = _post_stream(url, payload, cab, cfg, vertex=True)
        else:
            raise
    cand = (out.get("candidates") or [{}])[0]
    partes = (cand.get("content") or {}).get("parts") or []
    texto = "".join(p.get("text", "") for p in partes if isinstance(p, dict))
    saltos = 0
    while (cand.get("finishReason") == "CONTINUATION" and cand.get("continuationToken")
           and saltos < 12):
        saltos += 1
        payload["continuationToken"] = cand["continuationToken"]
        out = _post_stream(url.replace("/v1/projects/", "/v1beta1/projects/"), payload, cab,
                           cfg, vertex=True)
        cand = (out.get("candidates") or [{}])[0]
        partes = (cand.get("content") or {}).get("parts") or []
        texto += "".join(p.get("text", "") for p in partes if isinstance(p, dict))
    if cand.get("finishReason") == "CONTINUATION":
        raise AskError(f"RESPUESTA INCOMPLETA: {model} siguió pidiendo continuación "
                       f"tras {saltos} tramos; no se entrega un texto truncado.")
    if not texto.strip():
        razon = cand.get("finishReason") or "sin finishReason"
        _um = out.get("usageMetadata") or {}
        pensados = _um.get("thoughtsTokenCount")
        if razon == "MAX_TOKENS" and not _reintento:
            nuevo = min(max(max_tokens * 4, 32000), TECHO_REINTENTO)
            print(f"[gemini] {model} agoto {max_tokens} tokens razonando; "
                  f"reintento con {nuevo} y razonamiento bajo...", file=sys.stderr)
            return _call_gemini_adc(cfg, model, prompt, system, nuevo, "low",
                                    _reintento=True)
        if razon == "MAX_TOKENS":
            raise AskError(
                f"PRESUPUESTO INSUFICIENTE: {model} agoto los {max_tokens} "
                f"tokens razonando ({pensados} en pensamiento) sin alcanzar a "
                f"responder. Reintenta con "
                f"--max-tokens {max(max_tokens * 3, 8000)}.")
        if razon in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"):
            raise AskError(
                f"RESPUESTA BLOQUEADA por el filtro de contenido de Google "
                f"({razon}).")
        raise AskError(
            f"respuesta vacia ({razon}): {json.dumps(out)[:400]}")
    if cand.get("finishReason") == "MAX_TOKENS" and not _reintento:
        nuevo = min(max(max_tokens * 4, 32000), TECHO_REINTENTO)
        print(f"[gemini] {model} truncado en {max_tokens} tokens; reintento con "
              f"{nuevo}...", file=sys.stderr)
        try:
            return _call_gemini_adc(cfg, model, prompt, system, nuevo, pensar,
                                    _reintento=True)
        except AskError:
            pass
    um = out.get("usageMetadata") or {}
    return texto, {"in": um.get("promptTokenCount"),
                   "out": um.get("candidatesTokenCount"),
                   "total": um.get("totalTokenCount"),
                   "auth": "adc-oauth", **out.get("_stream", {})}


def _contenido_sonar(out):
    """Texto de una respuesta chat; '' si falta choices/message/content."""
    elegido = (out.get("choices") or [{}])[0] if isinstance(out, dict) else {}
    msg = (elegido or {}).get("message") or {}
    return str(msg.get("content") or "").strip()


PROVEEDORES_SIN_SSE = ("sonar",)


def _call_openai(cfg, key, model, prompt, system, max_tokens, pensar=None, _reintento=False):
    try:
        return _call_openai_impl(cfg, key, model, prompt, system, max_tokens, pensar, _reintento)
    except AskError as exc:
        if not getattr(exc, "transport", False):
            raise
        if _reintento:
            exc.reintentable = False
            raise
        print(f"[{model}] transporte interrumpido; reintento streaming con razonamiento bajo", file=sys.stderr)
        try:
            return _call_openai_impl(cfg, key, model, prompt, system, max_tokens, "low", True)
        except AskError as retry:
            retry.reintentable = False
            raise


def _call_openai_impl(cfg, key, model, prompt, system, max_tokens, pensar=None,
                 _reintento=False):
    """Llama a un endpoint compatible con OpenAI.

    Los modelos de razonamiento (glm, kimi, algunos grok) gastan max_tokens
    PENSANDO antes de responder. Si el presupuesto se agota, 'content' llega
    vacio y todo el analisis queda en 'reasoning_content'. Se cuenta y descarta
    ese contenido, y se reintenta con mas presupuesto.
    """
    def _post_prov(u, p, h):
        if any(cfg["base_url"] == PROVIDERS[n]["base_url"]
               for n in PROVEEDORES_SIN_SSE):
            return _post(u, p, h, timeout=cfg.get("timeout"))
        p["stream"] = True
        if cfg.get("stream_usage", True):
            p["stream_options"] = {"include_usage": True}
        try:
            return _post_stream(u, p, h, cfg)
        except AskError as exc:
            if (getattr(exc, "status", None) in (400, 422)
                    and "stream_options" in str(exc) and "stream_options" in p):
                p.pop("stream_options")
                return _post_stream(u, p, h, cfg)
            raise
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if cfg.get("api_nueva_openai"):
        payload["max_completion_tokens"] = min(payload.pop("max_tokens"), 128000)
        if pensar:
            payload["reasoning_effort"] = {"low": "low", "high": "high",
                                           "max": "high"}.get(pensar, "medium")
        pensar_api = None
    else:
        pensar_api = pensar
    if pensar_api:
        if model.startswith("glm"):
            payload["thinking"] = {"type": pensar}
        else:
            payload["reasoning_effort"] = "high" if pensar == "max" else pensar

    try:
        out = _post_prov(url, payload,
                    {"content-type": "application/json",
                     "authorization": f"Bearer {key}"})
    except AskError as exc:
        _t = str(exc).lower()
        if ((_t.startswith("http 400") or _t.startswith("http 422"))
                and "max_tokens" in _t and max_tokens > 8192 and not _reintento):
            print(f"[{model}] rechazo max_tokens={max_tokens}; reintento con 8192",
                  file=sys.stderr)
            return _call_openai(cfg, key, model, prompt, system, 8192, pensar,
                                _reintento=True)
        _e = str(exc)
        _param_invalido = _e.startswith("HTTP 400") or _e.startswith("HTTP 422")
        if pensar and _param_invalido and any(
                tag in _e.lower() for tag in ("thinking", "reasoning_effort", "1210")):
            payload.pop("thinking", None)
            payload.pop("reasoning_effort", None)
            out = _post_prov(url, payload,
                        {"content-type": "application/json",
                         "authorization": f"Bearer {key}"})
        else:
            raise
    try:
        choice = out["choices"][0]
        msg = choice["message"]
        if not isinstance(msg, dict):
            raise TypeError
    except (KeyError, IndexError, TypeError):
        raise AskError(f"respuesta inesperada: {json.dumps(out)[:400]}") from None

    contenido = msg.get("content") or ""
    razonamiento = msg.get("reasoning_content") or ""
    if isinstance(razonamiento, list):
        razonamiento = "\n".join(str(b.get("text") or "") for b in razonamiento
                                 if isinstance(b, dict))
    razonamiento = str(razonamiento).strip()
    if isinstance(contenido, list):
        partes, pensado = [], []
        for bloque in contenido:
            if not isinstance(bloque, dict):
                continue
            if bloque.get("type") == "text":
                partes.append(str(bloque.get("text") or ""))
            elif bloque.get("type") == "thinking":
                for sub in bloque.get("thinking") or []:
                    if isinstance(sub, dict):
                        pensado.append(str(sub.get("text") or ""))
        contenido = "".join(partes)
        razonamiento = razonamiento or "\n".join(pensado).strip()
    texto = str(contenido).strip()
    motivo = choice.get("finish_reason")
    usage = _norm_usage(out.get("usage"))
    usage["finish_reason"] = motivo
    usage.update(out.get("_stream", {}))

    if texto and motivo == "length" and not _reintento:
        nuevo = min(max(max_tokens * 4, 32000), TECHO_REINTENTO)
        print(f"[{model}] respuesta truncada en {max_tokens} tokens; reintento "
              f"con {nuevo}...", file=sys.stderr)
        try:
            return _call_openai(cfg, key, model, prompt, system, nuevo, pensar,
                                _reintento=True)
        except AskError as exc:
            print(f"[{model}] el reintento fallo ({str(exc)[:90]}); se entrega la "
                  f"respuesta truncada", file=sys.stderr)
            usage["truncada"] = True
            return texto, usage
    if texto:
        return texto, usage

    if not _reintento:
        nuevo = min(max(max_tokens * 4, 32000), TECHO_REINTENTO)
        print(f"[{model}] respuesta vacia (finish_reason={motivo}); reintento "
              f"con {nuevo} y razonamiento bajo...", file=sys.stderr)
        return _call_openai(cfg, key, model, prompt, system, nuevo, "low", _reintento=True)

    exc = AskError(
        f"respuesta vacia (finish_reason={motivo}). Es un modelo de "
        f"razonamiento sin presupuesto suficiente: sube --max-tokens, o usa "
        f"--no-thinking para desactivar el razonamiento.")
    exc.usage = usage
    raise exc


def _anthropic_thinking(model, pensar, max_tokens):
    """Control explicito: low por omision, sin elevar el techo de gasto.

    https://platform.claude.com/docs/en/build-with-claude/thinking
    Sonnet 5.5 piensa por omision y NO admite disabled ni budget_tokens.
    Sin herramientas, between_tools produce solamente la respuesta final.
    """
    nivel = pensar or "low"
    if nivel not in ("low", "high", "max"):
        raise AskError(f"nivel de pensamiento Claude no valido: {nivel}")
    moderno = (re.match(r"^claude-(?:sonnet|opus|haiku)-5(?:-|$)", model)
               or model.startswith(("claude-fable-", "claude-mythos-"))
               or re.match(r"^claude-(?:opus-4-[678]|sonnet-4-6)(?:-|$)", model))
    if moderno:
        tipo = "adaptive"
        if nivel == "low":
            if re.match(r"^claude-sonnet-5-5(?:-|$)", model):
                tipo = "between_tools"
            elif not (model.startswith(("claude-fable-", "claude-mythos-"))
                      or re.match(r"^claude-opus-5-5(?:-|$)", model)):
                tipo = "disabled"
        esfuerzo = nivel
        if nivel == "max" and model.startswith(("claude-fable-", "claude-mythos-")):
            esfuerzo = "xhigh"
        return {"thinking": {"type": tipo}, "output_config": {"effort": esfuerzo}}
    if nivel == "low":
        return {"thinking": {"type": "disabled"}}
    if max_tokens <= 1024:
        raise AskError("Claude requiere --max-tokens > 1024 para --thinking high|max")
    presupuesto = min(8192 if nivel == "high" else 16384,
                      max(1024, max_tokens // 2), max_tokens - 1)
    return {"thinking": {"type": "enabled", "budget_tokens": presupuesto}}


def _anthropic_resultado(out):
    """Misma extraccion para objetos SDK y JSON; nunca confundir pensar con texto."""
    def campo(obj, nombre, defecto=None):
        return obj.get(nombre, defecto) if isinstance(obj, dict) else getattr(obj, nombre, defecto)

    bloques = campo(out, "content") or []
    texto = "".join(campo(b, "text") or "" for b in bloques
                    if campo(b, "type") == "text")
    uso = campo(out, "usage")
    usage = _norm_usage({"input_tokens": campo(uso, "input_tokens"),
                         "output_tokens": campo(uso, "output_tokens")})
    if usage["in"] is not None and usage["out"] is not None:
        usage["total"] = usage["in"] + usage["out"]
    motivo = campo(out, "stop_reason")
    usage["stop_reason"] = motivo
    usage["reasoning_bytes"] = sum(len((campo(b, "thinking") or "").encode("utf-8"))
                                   for b in bloques if campo(b, "type") == "thinking")
    usage["cache_escrita"] = campo(uso, "cache_creation_input_tokens")
    usage["cache_leida"] = campo(uso, "cache_read_input_tokens")
    if not texto.strip():
        tipos = ",".join(sorted({str(campo(b, "type", "?")) for b in bloques}))
        exc = AskError(
            f"Claude: respuesta vacia, sin texto final (stop_reason={motivo}; "
            f"bloques={tipos or 'ninguno'}; output_tokens={usage.get('out')}). "
            "Se agoto el presupuesto antes de la respuesta final.")
        exc.usage = usage
        exc.reintentable = False
        raise exc
    if motivo == "max_tokens":
        print("[claude] respuesta truncada por max_tokens", file=sys.stderr)
        usage["truncada"] = True
    return texto, usage


_MARCA_ADJUNTO = "\n--- contenido de "
_MIN_CACHE = 4000


def _contenido_con_cache(prompt):
    """Cache de prompts de Anthropic.

    Los adjuntos de --file van PRIMERO y marcados como cache efimera; la
    instruccion va despues. Asi, mandar el mismo documento varias veces con
    preguntas distintas reutiliza el prefijo y se cobra a una fraccion del
    precio. Sin adjuntos largos, el contenido sale igual que antes.
    """
    corte = prompt.find(_MARCA_ADJUNTO)
    if corte < 0:
        return prompt
    instruccion, adjuntos = prompt[:corte].strip(), prompt[corte:].lstrip("\n")
    if len(adjuntos) < _MIN_CACHE:
        return prompt
    bloques = [{"type": "text", "text": adjuntos,
                "cache_control": {"type": "ephemeral"}}]
    if instruccion:
        bloques.append({"type": "text", "text": instruccion})
    return bloques


def _call_anthropic(key, model, prompt, system, max_tokens, pensar=None,
                    _reintento=False):
    try:
        return _call_anthropic_impl(key, model, prompt, system, max_tokens, pensar, _reintento)
    except AskError as exc:
        if (model.startswith("claude-fable-") and not _reintento
                and getattr(exc, "usage", {}).get("stop_reason") == "max_tokens"):
            nivel = {"max": "high", "high": "low"}.get(pensar, "low")
            nuevo = min(max(max_tokens * 2, 64000), TECHO_REINTENTO)
            print(f"[claude] {model} vacio por agotar el techo pensando; "
                  f"reintento con esfuerzo {nivel} y techo {nuevo}", file=sys.stderr)
            return _call_anthropic_impl(key, model, prompt, system, nuevo, nivel, True)
        raise


def _call_anthropic_impl(key, model, prompt, system, max_tokens, pensar=None,
                    _reintento=False):
    """Usa el SDK nativo de anthropic; cae a HTTP directo si no esta instalado."""
    razona_siempre = bool(model.startswith(("claude-fable-", "claude-mythos-"))
                          or re.match(r"^claude-opus-5(?:-|$)", model))
    if razona_siempre and max_tokens < 32000:
        max_tokens = 32000
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": _contenido_con_cache(prompt)}],
        **({"system": system} if system else {}),
        **_anthropic_thinking(model, pensar, max_tokens),
    }
    try:
        import anthropic
    except ImportError:
        out = _post(
            "https://api.anthropic.com/v1/messages",
            payload,
            {
                "content-type": "application/json",
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            },
        )
        return _anthropic_resultado(out)

    cliente = anthropic.Anthropic(api_key=key, base_url="https://api.anthropic.com", timeout=1800 if (razona_siempre or max_tokens > 16000) else TIMEOUT)
    try:
        if razona_siempre or payload["max_tokens"] > 16000:
            with cliente.messages.stream(**payload) as flujo:
                msg = flujo.get_final_message()
        else:
            msg = cliente.messages.create(**payload)
    except anthropic.APIStatusError as exc:
        raise AskError(f"HTTP {exc.status_code}: {redactar(exc)[:400]}") from None
    except anthropic.APIError as exc:
        raise AskError(f"anthropic: {redactar(exc)[:400]}") from None

    try:
        texto, usage = _anthropic_resultado(msg)
    except AskError as exc:
        exc.usage["streaming"] = razona_siempre or payload["max_tokens"] > 16000
        raise
    usage["streaming"] = razona_siempre or payload["max_tokens"] > 16000
    if usage.get("truncada") and not _reintento:
        nuevo = min(max(payload["max_tokens"] * 4, 32000), TECHO_REINTENTO)
        print(f"[claude] {model} truncado en {payload['max_tokens']} tokens; "
              f"reintento con {nuevo}...", file=sys.stderr)
        try:
            return _call_anthropic(key, model, prompt, system, nuevo, pensar,
                                   _reintento=True)
        except AskError:
            print("[claude] el reintento fallo; se entrega la respuesta truncada",
                  file=sys.stderr)
    return texto, usage


def call(name, prompt, model=None, system=None, max_tokens=4096, pensar=None,
         reintentos=4):
    """Llama a un proveedor, reintentando ante limites de peticiones.

    Los proveedores frenan con HTTP 429 cuando se les mandan varias llamadas a
    la vez, cosa habitual en un lote o un enjambre. Se espera con retroceso
    exponencial en vez de dar el archivo por perdido.
    """
    ultimo = None
    import contextlib
    for intento in range(reintentos):
        try:
            with _SEMAFOROS.get(name) or contextlib.nullcontext():
                return _call_una_vez(name, prompt, model, system, max_tokens, pensar)
        except AskError as exc:
            ultimo = exc
            if not getattr(exc, "reintentable", True):
                raise
            m = str(exc).lower()
            es_timeout = "timed out" in m
            transitorio = ("429" in m or "rate limit" in m
                           or "too many requests" in m or "503" in m
                           or es_timeout or "error de red" in m)
            if es_timeout and (_EN_CADENA or intento >= 1):
                raise
            if not transitorio or intento == reintentos - 1:
                raise
            espera = (2 ** intento * 3) if _EN_CADENA else (10, 25, 45)[min(intento, 2)]
            print(f"[{name}] limite o fallo transitorio; reintento "
                  f"{intento + 2}/{reintentos} en {espera}s", file=sys.stderr)
            time.sleep(espera)
    raise ultimo if ultimo else AskError("fallo desconocido")


SATURADO_RESPALDO = {"kimi-k3.1-pro": "kimi-k3", "kimi-k3": "kimi-k2.6",
                     "gemini-3.8-flash": "gemini-3-flash-preview",
                     "gemini-3-flash-preview": "gemini-2.5-flash",
                     "gemini-4-carbon": "gemini-4-argon",
                     "gemini-4-argon": "gemini-3.1-pro-preview",
                     "gemini-4-hydrogen": "gemini-3.8-flash",
                     "gemini-4-neon": "gemini-4-argon"}

import threading as _th
_SEMAFOROS = {"gemini": _th.BoundedSemaphore(3), "kimi": _th.BoundedSemaphore(2),
              "grok": _th.BoundedSemaphore(3), "deepseek": _th.BoundedSemaphore(4)}

GEMINI_RESPALDO = {
    "gemini-4-hydrogen": "gemini-3.8-flash",
    "gemini-4-neon": "gemini-4-argon",
    "gemini-4-carbon": "gemini-4-argon",
    "gemini-3.8-flash": "gemini-3-flash-preview",
    "gemini-4-argon": "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview": "gemini-2.5-pro",
    "gemini-3-flash-preview": "gemini-2.5-flash",
}


def _call_una_vez(name, prompt, model=None, system=None, max_tokens=4096,
                  pensar=None):
    """Envoltorio: ante un modelo preview de Gemini inexistente, usa el estable."""
    model = model or os.environ.get(f"ORQUESTA_MODEL_{name.upper()}") or PROVIDERS[name]["model"]
    visitados = set()
    while True:
        visitados.add(model)
        try:
            texto, usage = _call_una_vez_base(name, prompt, model, system,
                                              max_tokens, pensar)
            if isinstance(usage, dict) and len(visitados) > 1:
                usage["modelo_efectivo"] = model
            return texto, usage
        except AskError as exc:
            txt = str(exc).lower()
            estable = GEMINI_RESPALDO.get(model) if name == "gemini" else None
            alterno = SATURADO_RESPALDO.get(model)
            if (alterno and alterno not in visitados
                    and ("overloaded" in txt or "sobrecarg" in txt or "429" in txt
                         or "limite de peticiones" in txt)):
                print(f"[{name}] {model} saturado; uso {alterno}", file=sys.stderr)
                model = alterno
                continue
            nombra_modelo = f"models/{model.lower()}" in txt
            if (estable and estable not in visitados and nombra_modelo
                    and ("404" in txt or "not_found" in txt or "not found" in txt)):
                print(f"[gemini] {model} no disponible; uso {estable}", file=sys.stderr)
                model = estable
                continue
            raise


def _call_codex_cli(model, prompt, system, pensar=None, timeout=1200):
    """Codex CLI no interactivo (codex exec), en modo solo lectura y en una
    carpeta temporal vacia. No recibe las claves de los demas proveedores.
    Ojo: 'solo lectura' impide escribir, pero Codex puede LEER archivos del
    equipo si el contenido enviado se lo pide. No usar con material sensible.

    El prompt va por stdin ('-') para no chocar con el limite de la linea de
    ordenes de Windows. La respuesta final se lee de --output-last-message.
    """
    import subprocess
    import tempfile
    exe = _ejecutable_confiable("codex")
    if not exe:
        raise AskError("Codex CLI no esta instalado o no es confiable "
                       "(npm i -g @openai/codex)")
    entrada = (f"[Instrucciones]\n{system}\n\n" if system else "") + prompt
    with tempfile.TemporaryDirectory(prefix="orquesta-codex-") as tmp:
        salida = Path(tmp) / "respuesta.txt"
        lanzador = ([os.environ.get("COMSPEC", "cmd.exe"), "/c", exe]
                    if exe.lower().endswith((".cmd", ".bat")) else [exe])
        cmd = [*lanzador, "exec", "--skip-git-repo-check", "-s", "read-only",
               "-C", tmp, "-o", str(salida)]
        if model and model != "auto":
            cmd += ["-m", model]
        esfuerzo = {"low": "low", "high": "high", "max": "high"}.get(pensar or "")
        if esfuerzo:
            cmd += ["-c", f'model_reasoning_effort="{esfuerzo}"']
        cmd.append("-")
        entorno = {k: v for k, v in os.environ.items()
                   if k not in VARIABLES_PROPIAS
                   and not re.search(r"(KEY|TOKEN|SECRET|PASSWORD)", k, re.I)}
        try:
            r = subprocess.run(cmd, input=entrada, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=timeout, cwd=tmp, env=entorno)
        except subprocess.TimeoutExpired:
            raise AskError(f"Codex no respondio en {timeout} s")
        texto = salida.read_text(encoding="utf-8", errors="replace") if salida.exists() else ""
        if r.returncode != 0 or not texto.strip():
            detalle = redactar((r.stderr or r.stdout or "").strip())[-400:]
            if "usage limit" in detalle.lower() or "rate limit" in detalle.lower():
                raise AskError("LIMITE DE PETICIONES: la suscripcion de Codex agoto su cupo; " + detalle)
            raise AskError(f"Codex fallo (codigo {r.returncode}): {detalle}")
    m = re.search(r"tokens used\s*\n?\s*([\d,]+)", (r.stderr or "") + (r.stdout or ""))
    total = int(m.group(1).replace(",", "")) if m else None
    return texto.strip(), {"in": None, "out": None, "total": total,
                           "auth": "codex-cli"}


def _call_una_vez_base(name, prompt, model=None, system=None, max_tokens=4096,
                       pensar=None):
    """Un unico intento. Devuelve (texto, usage). Registra el resultado."""
    cfg = PROVIDERS[name]
    max_tokens = max(max_tokens or 0, PISO_TOKENS.get(name, 0)) or 4096
    model = model or os.environ.get(f"ORQUESTA_MODEL_{name.upper()}") or cfg["model"]
    inicio = time.monotonic()
    umbral = int(os.environ.get("ORQUESTA_AVISO_ADJUNTO_BYTES", 40 * 1024))
    corte = prompt.find(_MARCA_ADJUNTO)
    if (name in ("glm", "kimi", "grok", "mistral") and corte >= 0
            and umbral > 0 and len(prompt[corte:].encode("utf-8")) > umbral):
        print(f"[{name}] adjunto supera {umbral} bytes. "
              "Se sugiere partir el archivo antes de enviarlo.", file=sys.stderr)
    if ADJUNTOS_BINARIOS and not (name == "gemini"
                                  and _gemini_modo() == "adc"):
        raise AskError(
            f"{name} no recibe imágenes ni PDF por esta vía: "
            f"{', '.join(n for _t, _d, n in ADJUNTOS_BINARIOS)}. Use --provider gemini.")
    usage = None
    try:
        if (name == "gemini" and ADJUNTOS_BINARIOS
                and model == PROVIDERS["gemini"]["model"]):
            model = "gemini-4-neon"
        if name == "codex":
            texto, usage = _call_codex_cli(model, prompt, system, pensar,
                                           cfg.get("timeout", 1200))
        elif name == "gemini" and _gemini_modo() == "adc":
            texto, usage = _call_gemini_adc(cfg, model, prompt, system, max_tokens,
                                            pensar)
        else:
            (key,) = _requerir(cfg["env"])
            if cfg["style"] == "anthropic":
                texto, usage = _call_anthropic(key, model, prompt, system, max_tokens, pensar)
            else:
                texto, usage = _call_openai(cfg, key, model, prompt, system,
                                            max_tokens, pensar)
        if not isinstance(texto, str) or not texto.strip():
            raise AskError(f"{name}: respuesta vacia, sin texto final")
    except AskError as exc:
        ms = int((time.monotonic() - inicio) * 1000)
        log_call(name, model, False, usage=getattr(exc, "usage", usage),
                 error=exc, prompt=prompt, ms=ms)
        raise
    except Exception as exc:
        ms = int((time.monotonic() - inicio) * 1000)
        log_call(name, model, False, error=exc, prompt=prompt, ms=ms)
        raise AskError(f"{type(exc).__name__}: {redactar(exc)[:200]}") from None
    ms = int((time.monotonic() - inicio) * 1000)
    log_call(name, model, True, usage=usage, prompt=prompt, ms=ms)
    return texto, usage


def _imprimir_resultado(r, con_cabecera):
    """Imprime la respuesta de un proveedor, o su fallo con el diagnostico."""
    if con_cabecera:
        print(f"\n===== {r['provider']} ({r['model']}) =====")
    if r["ok"]:
        print(r["content"])
    else:
        print(f"[FALLO {r['provider']} / {r['model']}] {r['error']}",
              file=sys.stderr)
        if r.get("diagnostico"):
            print(f"  >> {r['diagnostico']}", file=sys.stderr)


def cmd_list():
    print(f"{'PROVEEDOR':10} {'MODELO POR DEFECTO':28} {'VARIABLE':26} ESTADO")
    print("-" * 78)
    for name, cfg in PROVIDERS.items():
        modelo = os.environ.get(f"ORQUESTA_MODEL_{name.upper()}") or cfg["model"]
        estado = "configurado" if os.environ.get(cfg["env"]) else "SIN CLAVE"
        print(f"{name:10} {modelo:28} {cfg['env']:26} {estado}")
    print()
    print(f"\nregistro: {LOG_FILE.name} (ORQUESTA_LOG_FILE para moverlo)")
    return 0


PRECIOS = {
    "deepseek": (0.28, 0.42),
    "kimi":     (0.60, 2.50),
    "glm":      (0.60, 2.20),
    "gemini":   (0.30, 2.50),
    "grok":     (3.00, 15.00),
    "mistral":  (2.00, 6.00),
    "sonar":    (3.00, 15.00),
    "groq":     (0.15, 0.60),
    "claude":   (3.00, 15.00),
}


PRECIOS_MODELO = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-opus-5-5":  (4.00, 20.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "gpt-6.2-astra": (8.00, 40.00),
    "gpt-6.2-sol":   (2.00, 10.00),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6-luna":    (0.10, 0.50),
    "gemini-4-neon":     (3.00, 15.00),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-4-carbon":  (2.00, 10.00),
    "gemini-4-argon":   (2.00, 10.00),
}


def _precio(proveedor, modelo):
    for prefijo, precio in PRECIOS_MODELO.items():
        if (modelo or "").startswith(prefijo):
            return precio
    return PRECIOS.get(proveedor, (0.0, 0.0))


def cmd_costs(dias=30):
    """Estima el gasto por proveedor leyendo orquesta_log.jsonl."""
    from datetime import timedelta
    corte = datetime.now(timezone.utc) - timedelta(days=dias)
    acum, total_in, total_out, llamadas, fallos = {}, 0, 0, 0, 0
    try:
        with LOG_FILE.open(encoding="utf-8") as fh:
            for linea in fh:
                try:
                    d = json.loads(linea)
                    ts = datetime.fromisoformat(d["ts"])
                except (ValueError, KeyError):
                    continue
                if ts < corte:
                    continue
                llamadas += 1
                p = d.get("provider", "?")
                if not d.get("ok"):
                    fallos += 1
                u = d.get("usage") or {}
                ent, sal = (u.get("in") or 0), (u.get("out") or 0)
                total_in += ent
                total_out += sal
                a = acum.setdefault(p, {"n": 0, "in": 0, "out": 0, "ms": 0,
                                        "usd": 0.0})
                pe, ps = _precio(p, d.get("model"))
                a["usd"] += ent / 1e6 * pe + sal / 1e6 * ps
                a["n"] += 1
                a["in"] += ent
                a["out"] += sal
                a["ms"] += d.get("latency_ms") or 0
    except OSError:
        print(f"no se pudo leer {LOG_FILE.name}", file=sys.stderr)
        return 1

    if not llamadas:
        print(f"Sin llamadas registradas en los ultimos {dias} dias.")
        return 0

    print(f"GASTO ESTIMADO — ultimos {dias} dias")
    print("=" * 74)
    print(f"{'PROVEEDOR':10} {'LLAMADAS':>9} {'TOK.ENT':>10} {'TOK.SAL':>10} "
          f"{'LAT.MEDIA':>10} {'USD EST.':>10}")
    print("-" * 74)
    total_usd = 0.0
    for p, a in sorted(acum.items(), key=lambda kv: -kv[1]["n"]):
        usd = a["usd"]
        total_usd += usd
        lat = a["ms"] / a["n"] / 1000 if a["n"] else 0
        print(f"{p:10} {a['n']:>9} {a['in']:>10,} {a['out']:>10,} "
              f"{lat:>9.1f}s {usd:>10.4f}")
    print("-" * 74)
    print(f"{'TOTAL':10} {llamadas:>9} {total_in:>10,} {total_out:>10,} "
          f"{'':>10} {total_usd:>10.4f}")
    if fallos:
        print(f"\n{fallos} llamada(s) fallida(s). La mayoria no se cobra, pero un fallo despues de procesar la peticion si puede cobrarse.")
    print("\nPrecios ESTIMADOS (USD por millon de tokens). Verificalos en cada")
    print("consola y ajusta la tabla PRECIOS dentro de orquesta.py si no cuadran.")
    return 0


def cmd_catalogos():
    """Imprime en JSON los modelos que cada proveedor lista hoy en /models.

    Sirve para detectar modelos nuevos o retirados. Solo lectura: no cambia
    ningun modelo fijado."""
    salida = {}
    for nombre, cfg in PROVIDERS.items():
        if nombre == "gemini" or not disponible(nombre):
            continue
        key = os.environ.get(cfg["env"], "")
        if cfg["style"] == "anthropic":
            url = "https://api.anthropic.com/v1/models?limit=100"
            cab = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        else:
            base = (cfg.get("base_url") or "").rstrip("/")
            if not base:
                continue
            url = base + "/models"
            cab = {"Authorization": "Bearer " + key}
        cab["User-Agent"] = USER_AGENT
        try:
            with _OPENER.open(urllib.request.Request(url, headers=cab),
                              timeout=30) as r:
                datos = json.loads(r.read().decode("utf-8", "replace"))
            lista = datos.get("data") or datos.get("models") or []
            salida[nombre] = sorted({(m.get("id") or m.get("name") or "")
                                     for m in lista if isinstance(m, dict)} - {""})
        except Exception as exc:
            salida[nombre] = "error: " + redactar(str(exc))[:120]
    try:
        proyecto = (os.environ.get("GEMINI_PROJECT_ID")
                    or os.environ.get("GOOGLE_CLOUD_PROJECT"))
        req = urllib.request.Request(
            "https://aiplatform.googleapis.com/v1beta1/publishers/google/models?pageSize=300",
            headers={"authorization": "Bearer " + _token_adc(),
                     "x-goog-user-project": proyecto or "",
                     "User-Agent": USER_AGENT})
        with _OPENER.open(req, timeout=60) as r:
            datos = json.loads(r.read().decode("utf-8", "replace"))
        salida["gemini"] = sorted(m["name"].split("/")[-1]
                                  for m in datos.get("publisherModels", [])
                                  if "gemini" in m.get("name", ""))
    except Exception as exc:
        salida["gemini"] = "error: " + redactar(str(exc))[:120]
    print(json.dumps(salida, ensure_ascii=False))
    return 0


def cmd_batch(patron, prompt, proveedores, system, max_tokens, salida,
              concurrencia, pensar=None):
    """Aplica el mismo prompt a MUCHOS archivos, en paralelo.

    Reparte los archivos entre los proveedores dados (round-robin), de modo que
    N proveedores procesan N archivos a la vez. Un archivo que falla NO detiene
    el lote: queda registrado con su error y el resto continua.
    """
    from glob import glob
    rutas = sorted(Path(p) for p in glob(patron, recursive=True)
                   if Path(p).is_file())
    if not rutas:
        raise AskError(f"ningun archivo coincide con: {patron}")

    if salida and Path(salida).resolve() in {r.resolve() for r in rutas}:
        raise AskError("--out coincide con un archivo de entrada del lote; elige otro nombre")

    vivos = [p for p in proveedores if disponible(p)]
    if not vivos:
        raise AskError("ninguno de los proveedores indicados tiene clave")

    print(f"Lote: {len(rutas)} archivo(s) entre {len(vivos)} proveedor(es) "
          f"({', '.join(vivos)}), {concurrencia} en paralelo", file=sys.stderr)

    def procesar(par):
        i, ruta = par
        prov = vivos[i % len(vivos)]
        try:
            contenido = ruta.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"archivo": str(ruta), "provider": prov, "ok": False,
                    "error": f"lectura: {exc}"}
        texto = f"{prompt}\n\n--- contenido de {ruta.name} ---\n{contenido}"
        guardia_pii(texto, [prov], GUARDIA_ACTIVA)
        try:
            resp, usage = call(prov, texto, None, system, max_tokens, pensar)
            print(f"  OK    {ruta.name}  ({prov})", file=sys.stderr)
            return {"archivo": str(ruta), "provider": prov, "ok": True,
                    "content": resp, "usage": usage}
        except AskError as exc:
            d = diagnosticar(str(exc), prov)
            print(f"  FALLO {ruta.name}  ({prov}) {d or str(exc)[:60]}",
                  file=sys.stderr)
            return {"archivo": str(ruta), "provider": prov, "ok": False,
                    "error": redactar(exc), "diagnostico": d}

    with ThreadPoolExecutor(max_workers=concurrencia) as pool:
        resultados = list(pool.map(procesar, enumerate(rutas)))

    ok = sum(1 for r in resultados if r["ok"])
    if salida:
        Path(salida).write_text(
            json.dumps(resultados, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n{ok}/{len(resultados)} procesados. Resultados en {salida}",
              file=sys.stderr)
    else:
        print(json.dumps(resultados, ensure_ascii=False, indent=2))
        print(f"\n{ok}/{len(resultados)} procesados.", file=sys.stderr)
    return 0 if ok else 1


def cmd_doctor():
    """Verifica TODO el sistema con llamadas reales. Responde a la pregunta
    '¿esto sigue funcionando?' sin tener que adivinar."""
    print("REVISION COMPLETA DEL SISTEMA")
    print("=" * 62)

    print("\n[1/2] Proveedores (llamada real a cada uno)")
    nombres = list(PROVIDERS)

    def probar(n):
        try:
            texto, _ = call(n, "Responde solo: OK", max_tokens=3000)
            return n, bool(texto.strip()), ""
        except AskError as exc:
            return n, False, diagnosticar(str(exc), n) or str(exc)[:60]

    with ThreadPoolExecutor(max_workers=len(nombres)) as pool:
        res = list(pool.map(probar, nombres))
    vivos = 0
    for n, ok, det in res:
        if ok:
            vivos += 1
            print(f"  OK     {n}")
        else:
            print(f"  FALLO  {n:9} {det}")

    print("\n[2/2] Credenciales de Google (Gemini via Vertex AI)")
    try:
        _token_adc()
        print("  OK     token OAuth vigente")
    except AskError:
        print("  FALLO  sin credenciales ADC. En una terminal REAL ejecuta:")
        print("         gcloud auth application-default login --no-launch-browser")

    print("\n" + "=" * 62)
    print(f"RESUMEN: {vivos}/{len(nombres)} proveedores")
    if vivos == len(nombres):
        print("Todo operativo.")
    else:
        print("Revisa los FALLO de arriba: cada uno indica que hacer.")
    return 0 if vivos else 1


def construir_prompt(args, ap):
    partes = []
    if args.prompt:
        partes.append(args.prompt)
    for nombre in args.file or []:
        ruta = Path(nombre)
        tipo = _TIPOS_BINARIOS.get(ruta.suffix.lower())
        try:
            if tipo:
                ADJUNTOS_BINARIOS.append((tipo, ruta.read_bytes(), ruta.name))
                partes.append(f"\n--- adjunto binario: {ruta.name} ({tipo}) ---")
                continue
            contenido = ruta.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            ap.error(f"no se pudo leer --file {ruta}: {exc}")
            raise SystemExit(2)
        partes.append(f"\n--- contenido de {ruta.name} ---\n{contenido}")
    if args.stdin or (not partes and not sys.stdin.isatty()):
        partes.append(sys.stdin.read())
    texto = "\n".join(p for p in partes if p and p.strip())
    if not texto.strip():
        ap.error("prompt vacio: usa --prompt, --file o --stdin")
    return texto


def main():
    ap = argparse.ArgumentParser(
        prog="orquesta.py",
        description="Enrutador multi-proveedor de modelos de lenguaje con cadenas de respaldo.")
    ap.add_argument("--provider", "-p",
                    help="proveedor o lista separada por comas: "
                         + ", ".join(PROVIDERS) + ". Usa 'auto' para todos los "
                         "que tengan clave")
    ap.add_argument("--role", "-r", choices=sorted(ROLES),
                    help="rol con CADENA DE RESPALDO: prueba proveedores en "
                         "orden hasta que uno responda. Nunca deja varada la "
                         "tarea por un proveedor caido o sin saldo")
    ap.add_argument("--cobertura", type=int, metavar="SEG", default=0,
                    help="con --role: si el primer proveedor no ha respondido "
                         "en SEG segundos, lanza el segundo en paralelo y se "
                         "queda con la primera respuesta valida. Recorta la "
                         "espera de cola; puede costar dos llamadas. Solo para "
                         "tareas donde el tiempo importa (p. ej. 60)")
    ap.add_argument("--prompt", help="texto de la consulta")
    ap.add_argument("--model", help="sobrescribe el modelo por defecto")
    ap.add_argument("--system", help="instruccion de sistema opcional")
    ap.add_argument("--file", action="append",
                    help="anexa un archivo al prompt; se puede repetir. Imágenes "
                         "(png, jpg, webp, gif) y PDF van como binario, solo a gemini")
    ap.add_argument("--stdin", action="store_true", help="lee tambien de stdin")
    ap.add_argument("--json", action="store_true",
                    help="salida estructurada en JSON (una entrada por proveedor)")
    ap.add_argument("--max-tokens", type=int, default=8192,
                    help="presupuesto de salida (def. 8192). Los modelos de "
                         "razonamiento lo consumen pensando: sube a 30000+ "
                         "para revisar archivos grandes")
    ap.add_argument("--thinking", choices=("low", "high", "max"),
                    help="nivel de razonamiento en modelos que lo soportan "
                         "(glm, Claude). Claude usa low por omision; high/max "
                         "comparten --max-tokens con la respuesta. 'low' = "
                         "respuesta directa y barata; 'max' = "
                         "analisis profundo. Se ignora si el proveedor no lo admite")
    ap.add_argument("--esfuerzo", choices=("bajo", "medio", "alto", "max"),
                    help="elige modelo y razonamiento segun la tarea: bajo = "
                         "rapido y barato; alto = modelos fuertes; max = lo mas "
                         "potente de cada fabricante (Gemini 4 Carbon, Claude Fable 5.2)")
    ap.add_argument("--no-thinking", action="store_true",
                    help="alias de --thinking low")
    ap.add_argument("--list", action="store_true",
                    help="muestra proveedores, modelos y estado de las claves")
    ap.add_argument("--doctor", action="store_true",
                    help="revision completa: llama a cada proveedor y "
                         "verifica las credenciales de Google")
    ap.add_argument("--catalogos", action="store_true",
                    help="modelos que cada proveedor lista hoy (JSON); para la renovacion")
    ap.add_argument("--costs", action="store_true",
                    help="gasto estimado por proveedor leyendo orquesta_log.jsonl")
    ap.add_argument("--dias", type=int, default=30,
                    help="ventana de dias para --costs (def. 30)")
    ap.add_argument("--guardia", action="store_true",
                    help="avisa si el texto contiene datos personales colombianos")

    b = ap.add_argument_group("procesamiento por lotes")
    b.add_argument("--batch", metavar="PATRON",
                   help="aplica --prompt a MUCHOS archivos en paralelo. "
                        "Ej: --batch 'docs/**/*.txt'. Reparte entre los "
                        "proveedores de --provider")
    b.add_argument("--out", metavar="ARCHIVO",
                   help="guarda los resultados del lote en un JSON")
    b.add_argument("--concurrencia", type=int, default=6,
                   help="archivos simultaneos en el lote (def. 6)")

    args = ap.parse_args()

    if args.list:
        return cmd_list()

    if args.doctor:
        return cmd_doctor()

    if args.catalogos:
        return cmd_catalogos()

    if args.costs:
        return cmd_costs(args.dias)

    provider_explicito = bool(args.provider)
    if args.role and not args.provider:
        args.provider = ROLES[args.role][0]
    if not args.provider:
        ap.error("se requiere --provider o --role (o --list / --doctor / --costs)")

    nombres = [n.strip().lower() for n in args.provider.split(",") if n.strip()]
    if nombres == ["auto"]:
        nombres = [n for n in PROVIDERS if disponible(n)]
        if not nombres:
            ap.error("ninguna clave configurada: revisa --list y el .env")
    desconocidos = [n for n in nombres if n not in PROVIDERS]
    if desconocidos:
        ap.error(f"proveedor desconocido: {', '.join(desconocidos)}. "
                 f"Validos: {', '.join(PROVIDERS)}")

    if args.batch:
        global GUARDIA_ACTIVA
        GUARDIA_ACTIVA = GUARDIA_ACTIVA or args.guardia
        if not args.prompt:
            ap.error("--batch requiere --prompt (la instruccion para cada archivo)")
        try:
            return cmd_batch(args.batch, args.prompt, nombres, args.system,
                             args.max_tokens, args.out, args.concurrencia,
                             "low" if args.no_thinking else args.thinking)
        except AskError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    prompt = construir_prompt(args, ap)
    guardia_pii(prompt, nombres, args.guardia or GUARDIA_ACTIVA)

    def ejecutar(name):
        esf = getattr(args, "esfuerzo", None)
        preferido = (MODELO_POR_ESFUERZO.get((name, esf or ""))
                     or MODELO_POR_ROL.get((name, args.role or "")))
        modelo = (args.model or os.environ.get(f"ORQUESTA_MODEL_{name.upper()}")
                  or preferido or PROVIDERS[name]["model"])
        pensar = ("low" if args.no_thinking else
                  args.thinking or ESFUERZO_PENSAR.get(esf or ""))
        techo = args.max_tokens
        if (preferido and not args.model and name != "claude"
                and techo < MIN_TOKENS_RAZONAMIENTO):
            techo = MIN_TOKENS_RAZONAMIENTO
        try:
            texto, usage = call(name, prompt, modelo, args.system,
                                techo, pensar)
            efectivo = (usage or {}).pop("modelo_efectivo", None) or modelo
            return {"provider": name, "model": efectivo, "ok": True,
                    "content": texto, "usage": usage}
        except Exception as exc:
            msg = redactar(exc) if isinstance(exc, AskError) \
                else f"{type(exc).__name__}: {redactar(exc)[:200]}"
            return {"provider": name, "model": modelo, "ok": False,
                    "error": msg, "diagnostico": diagnosticar(msg, name)}

    ya_impresos = set()
    if args.role:
        cadena = [n for n in ROLES[args.role] if n in PROVIDERS]
        if provider_explicito and args.provider.lower() != "auto":
            elegidos = [n.strip().lower() for n in args.provider.split(",")]
            filtrada = [n for n in cadena if n in elegidos]
            if not filtrada:
                print(f"error: ninguno de --provider ({', '.join(elegidos)}) "
                      f"pertenece al rol '{args.role}' "
                      f"({', '.join(ROLES[args.role])}). No se envio nada.",
                      file=sys.stderr)
                return 2
            cadena = filtrada
        caidos = [n for n in cadena if _racha_de_fallos(n)]
        if caidos:
            cadena = [n for n in cadena if n not in caidos] + caidos
            print(f"[cortacircuitos] al final de la cadena por fallos "
                  f"recientes: {', '.join(caidos)}", file=sys.stderr)
        global _ROL_ACTUAL, _EN_CADENA
        _ROL_ACTUAL, _EN_CADENA = args.role, len(cadena) > 1
        resultados, intentos = [], []
        vivos_cadena = [n for n in cadena if disponible(n)]
        vivos_cobertura = vivos_cadena
        if args.cobertura > 0 and len(vivos_cobertura) >= 2:
            import queue as _queue
            a, b = vivos_cobertura[0], vivos_cobertura[1]
            buzon = _queue.Queue()

            def _lanzar(nombre):
                threading.Thread(target=lambda: buzon.put((nombre, ejecutar(nombre))),
                                 daemon=True).start()

            _lanzar(a)
            lanzados, pendientes = [a], 1
            try:
                primero = buzon.get(timeout=args.cobertura)
            except _queue.Empty:
                primero = None
            if primero is None or not primero[1]["ok"]:
                print(f"[cobertura] {a} sin respuesta valida a los "
                      f"{args.cobertura} s; se lanza {b} en paralelo",
                      file=sys.stderr)
                _lanzar(b)
                lanzados.append(b)
                pendientes += 1
            recibidos = [primero] if primero else []
            while True:
                for nombre, r in recibidos:
                    if r["ok"] and not resultados:
                        resultados = [r]
                        print(f"[cobertura] rol '{args.role}' resuelto por "
                              f"{nombre}", file=sys.stderr)
                    elif not r["ok"]:
                        intentos.append(f"{nombre}: {r.get('diagnostico') or r['error'][:70]}")
                pendientes -= len(recibidos)
                if resultados or pendientes <= 0:
                    break
                recibidos = [buzon.get()]
            cadena = [n for n in cadena if n not in lanzados]
        for n in cadena:
            if resultados:
                break
            if not disponible(n):
                intentos.append(f"{n}: sin clave")
                continue
            r = ejecutar(n)
            if r["ok"]:
                if intentos:
                    print(f"[respaldo] rol '{args.role}' resuelto por {n} "
                          f"tras omitir: {'; '.join(intentos)}", file=sys.stderr)
                resultados = [r]
                break
            intentos.append(f"{n}: {r.get('diagnostico') or r['error'][:70]}")
        if not resultados:
            print(f"error: el rol '{args.role}' agoto toda su cadena de respaldo "
                  f"({' -> '.join(cadena)}):", file=sys.stderr)
            for i in intentos:
                print(f"  - {i}", file=sys.stderr)
            return 1
    else:
        from concurrent.futures import as_completed
        resultados = []
        with ThreadPoolExecutor(max_workers=max(1, len(nombres))) as pool:
            futuros = {pool.submit(ejecutar, n): n for n in nombres}
            for f in as_completed(futuros):
                r = f.result()
                resultados.append(r)
                if not args.json and len(nombres) > 1:
                    _imprimir_resultado(r, True)
                    ya_impresos.add(id(r))
                    sys.stdout.flush()
        orden = {n: i for i, n in enumerate(nombres)}
        resultados.sort(key=lambda r: orden.get(r["provider"], 99))

    if args.json:
        print(json.dumps(resultados, ensure_ascii=False, indent=2))
    else:
        for r in resultados:
            if id(r) in ya_impresos:
                continue
            if len(nombres) > 1:
                print(f"\n===== {r['provider']} ({r['model']}) =====")
            if r["ok"]:
                print(r["content"])
            else:
                print(f"[FALLO {r['provider']} / {r['model']}] {r['error']}",
                      file=sys.stderr)
                if r.get("diagnostico"):
                    print(f"  >> {r['diagnostico']}", file=sys.stderr)

    fallos = [r for r in resultados if not r["ok"]]
    if fallos and not args.json:
        print(f"\n{len(fallos)}/{len(resultados)} proveedor(es) fallaron: "
              f"{', '.join(r['provider'] for r in fallos)}", file=sys.stderr)
    return 1 if len(fallos) == len(resultados) else 0


if __name__ == "__main__":
    sys.exit(main())
