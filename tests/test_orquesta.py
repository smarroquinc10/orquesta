"""Pruebas sin red: no llaman a ningun proveedor ni necesitan claves."""
import importlib
import os
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import orquesta as o  # noqa: E402

CLAVE_FALSA = "clave-de-prueba-" + "x" * 16


class Redaccion(unittest.TestCase):
    def test_elimina_clave_y_variantes_codificadas(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": CLAVE_FALSA + "/+="}):
            v = CLAVE_FALSA + "/+="
            for texto in (f"error {v}", f"url?k={urllib.parse.quote(v, safe='')}",
                          f"q={urllib.parse.quote_plus(v)}"):
                self.assertNotIn(CLAVE_FALSA, o.redactar(texto))
                self.assertIn("[REDACTADO]", o.redactar(texto))

    def test_texto_sin_claves_queda_igual(self):
        self.assertEqual(o.redactar("HTTP 500 sin secretos"), "HTTP 500 sin secretos")


class Diagnostico(unittest.TestCase):
    def test_codigos_http(self):
        casos = {
            "HTTP 402 payment required": "FALTA METODO DE PAGO",
            "HTTP 429 too many requests": "LIMITE DE PETICIONES",
            "HTTP 401 invalid api key": "CLAVE INVALIDA",
            "insufficient_quota": "SALDO AGOTADO",
            "HTTP 404 model not found": "MODELO INEXISTENTE",
            "deepseek: respuesta vacia, sin texto final": "PRESUPUESTO INSUFICIENTE",
        }
        for mensaje, esperado in casos.items():
            self.assertTrue(o.diagnosticar(mensaje).startswith(esperado), mensaje)

    def test_incluye_consola_del_proveedor(self):
        self.assertIn("console.anthropic.com", o.diagnosticar("HTTP 401", "claude"))

    def test_resumen_error_no_guarda_cuerpo_remoto(self):
        r = o._resumen_error("HTTP 429: {\"detail\": \"texto del usuario\"}")
        self.assertTrue(r.startswith("HTTP 429"))
        self.assertNotIn("texto del usuario", r)


class Redirecciones(unittest.TestCase):
    def _probar(self, origen, destino, cabeceras):
        req = urllib.request.Request(origen, headers=cabeceras)
        return o._SinRedireccion().redirect_request(req, None, 302, "Found", {}, destino)

    def test_bloquea_otro_host_con_credencial(self):
        with self.assertRaises(o.AskError):
            self._probar("https://api.a.com/x", "https://evil.com/x", {"Authorization": "Bearer z"})

    def test_bloquea_bajar_a_http_con_credencial(self):
        with self.assertRaises(o.AskError):
            self._probar("https://api.a.com/x", "http://api.a.com/x", {"x-api-key": "z"})

    def test_permite_mismo_host_https(self):
        self.assertIsNotNone(self._probar("https://api.a.com/x", "https://api.a.com/y",
                                          {"Authorization": "Bearer z"}))


class EjecutableConfiable(unittest.TestCase):
    def test_ignora_binario_plantado_en_carpeta_actual(self):
        nombre = "herramienta_orquesta_prueba"
        ext = ".cmd" if os.name == "nt" else ""
        with tempfile.TemporaryDirectory() as tmp:
            plantado = Path(tmp) / (nombre + ext)
            plantado.write_text("echo plantado\n")
            plantado.chmod(0o755)
            previo = os.getcwd()
            try:
                os.chdir(tmp)
                with mock.patch.dict(os.environ, {"PATH": tmp + os.pathsep + "." + os.pathsep + os.environ.get("PATH", "")}):
                    self.assertIsNone(o._ejecutable_confiable(nombre))
            finally:
                os.chdir(previo)

    def test_encuentra_binario_en_ruta_absoluta_ajena(self):
        nombre = "herramienta_orquesta_prueba"
        ext = ".cmd" if os.name == "nt" else ""
        with tempfile.TemporaryDirectory() as bin_dir, tempfile.TemporaryDirectory() as trabajo:
            real = Path(bin_dir) / (nombre + ext)
            real.write_text("echo real\n")
            real.chmod(0o755)
            previo = os.getcwd()
            try:
                os.chdir(trabajo)
                with mock.patch.dict(os.environ, {"PATH": bin_dir}):
                    self.assertEqual(Path(o._ejecutable_confiable(nombre)), real.resolve())
            finally:
                os.chdir(previo)


class DatosPersonales(unittest.TestCase):
    def test_detecta_y_enmascara(self):
        hallazgos = o.detectar_pii("Contacto: persona@ejemplo.com, celular 3001234567")
        self.assertTrue(hallazgos)
        for _, _, muestra in hallazgos:
            self.assertNotIn("persona@ejemplo.com", muestra)
            self.assertNotIn("3001234567", muestra)

    def test_texto_limpio(self):
        self.assertEqual(o.detectar_pii("Resume este articulo tecnico"), [])


class Configuracion(unittest.TestCase):
    def test_env_solo_carga_variables_propias(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("MISTRAL_API_KEY=valor_prueba_123\nOTRA_VARIABLE=no\nORQUESTA_X=si\n")
            limpio = {k: v for k, v in os.environ.items()
                      if k not in ("MISTRAL_API_KEY", "OTRA_VARIABLE", "ORQUESTA_X")}
            with mock.patch.dict(os.environ, limpio, clear=True):
                o.load_env_file(env)
                self.assertEqual(os.environ.get("MISTRAL_API_KEY"), "valor_prueba_123")
                self.assertEqual(os.environ.get("ORQUESTA_X"), "si")
                self.assertNotIn("OTRA_VARIABLE", os.environ)

    def test_orden_de_rol_configurable(self):
        with mock.patch.dict(os.environ, {"ORQUESTA_ROL_RAPIDO": "deepseek, groq"}):
            m = importlib.reload(o)
            self.assertEqual(m.ROLES["rapido"], ["deepseek", "groq"])
        importlib.reload(o)

    def test_roles_solo_usan_proveedores_conocidos(self):
        for rol, cadena in o.ROLES.items():
            for p in cadena:
                self.assertIn(p, o.PROVIDERS, f"{rol}: {p}")


class RutaEnv(unittest.TestCase):
    def test_no_lee_env_de_la_carpeta_actual(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text("GEMINI_PROJECT_ID=plantado\n")
            previo = os.getcwd()
            try:
                os.chdir(tmp)
                sin = {k: v for k, v in os.environ.items() if k != "ORQUESTA_ENV_FILE"}
                with mock.patch.dict(os.environ, sin, clear=True):
                    self.assertNotEqual(o._ruta_env().resolve().parent, Path(tmp).resolve())
            finally:
                os.chdir(previo)

    def test_env_explicito(self):
        with mock.patch.dict(os.environ, {"ORQUESTA_ENV_FILE": "/ruta/elegida/.env"}):
            self.assertEqual(o._ruta_env(), Path("/ruta/elegida/.env"))


class LineaDeOrdenes(unittest.TestCase):
    def test_rol_sin_interseccion_no_envia_nada(self):
        with mock.patch.object(sys, "argv", ["orquesta", "--role", "documento",
                                             "--provider", "groq", "--prompt", "x"]), \
             mock.patch.object(o, "call", side_effect=AssertionError("no debia llamar")):
            self.assertEqual(o.main(), 2)


if __name__ == "__main__":
    unittest.main()
