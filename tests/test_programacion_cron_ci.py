# -*- coding: utf-8 -*-
"""
Pruebas unitarias para la arquitectura de ejecución puntual de workflows CI
y blindaje de coherencia TLS/cabeceras en `curl_cffi` para retail.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch
import requests

import APP.backend.scraper_periodico as sp
from APP.backend.mantenimiento.verificar_ventana_cron import decidir_ejecucion_ventana

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestProgramacionCronYBlindajeCffi(unittest.TestCase):
    def test_01_workflow_dispatch_siempre_autoriza_ejecucion(self):
        ejecutar, motivo = decidir_ejecucion_ventana(
            tipo="precios",
            evento="workflow_dispatch",
            supabase_url="https://example.supabase.co",
            supabase_key="dummy",
        )
        self.assertTrue(ejecutar)
        self.assertIn("workflow_dispatch", motivo)

    def test_02_schedule_precios_omite_si_ya_hay_4_lotes_completados(self):
        now_utc = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
        filas_mock = [
            {"id": i, "estado": "exitoso", "fecha_fin": (now_utc - timedelta(hours=2)).isoformat()}
            for i in range(1, 5)
        ]
        with patch(
            "APP.backend.mantenimiento.verificar_ventana_cron.consultar_corridas_recientes_postgrest",
            return_value=filas_mock,
        ):
            ejecutar, motivo = decidir_ejecucion_ventana(
                tipo="precios",
                evento="schedule",
                horas_ventana=15.0,
                supabase_url="https://example.supabase.co",
                supabase_key="dummy",
                ahora_utc=now_utc,
            )
        self.assertFalse(ejecutar)
        self.assertIn("ya completado", motivo)

    def test_03_schedule_precios_autoriza_si_solo_hubo_prueba_parcial_menor_a_4_lotes(self):
        now_utc = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
        filas_mock = [
            {"id": 1, "estado": "exitoso", "fecha_fin": (now_utc - timedelta(hours=3)).isoformat()}
        ]
        with patch(
            "APP.backend.mantenimiento.verificar_ventana_cron.consultar_corridas_recientes_postgrest",
            return_value=filas_mock,
        ):
            ejecutar, motivo = decidir_ejecucion_ventana(
                tipo="precios",
                evento="schedule",
                horas_ventana=15.0,
                supabase_url="https://example.supabase.co",
                supabase_key="dummy",
                ahora_utc=now_utc,
            )
        self.assertTrue(ejecutar)
        self.assertIn("1/4", motivo)

    def test_04_schedule_fail_open_ante_caida_temporal_de_red(self):
        with patch(
            "APP.backend.mantenimiento.verificar_ventana_cron.consultar_corridas_recientes_postgrest",
            side_effect= TimeoutError("Supabase timeout"),
        ):
            ejecutar, motivo = decidir_ejecucion_ventana(
                tipo="descubrimiento",
                evento="schedule",
                supabase_url="https://example.supabase.co",
                supabase_key="dummy",
            )
        self.assertTrue(ejecutar)
        self.assertIn("fail-open", motivo)

    def test_05_user_agents_100_por_ciento_chromium_sin_firefox_desalineado(self):
        for ua in sp.USER_AGENTS:
            self.assertIn("Chrome/", ua)
            self.assertNotIn("Firefox/", ua)

    def test_06_paris_invoca_peticion_resiliente_con_prefer_curl_cffi_true(self):
        real_sess = requests.Session()
        resp_200 = MagicMock(status_code=200, text="<html></html>")
        with patch.object(sp, "_peticion_retail_resiliente", return_value=resp_200) as m_pet:
            sp.extraer_variedades_paris(
                session=real_sess,
                url_directa="https://www.paris.cl/perfume-test-999.html",
                perfume_nombre="Sauvage",
                marca="Dior",
                volumen_ml_defecto=100,
            )
            self.assertGreaterEqual(m_pet.call_count, 1)
            for call_obj in m_pet.call_args_list:
                self.assertTrue(call_obj.kwargs.get("prefer_curl_cffi"))

    def test_07_ripley_prioriza_url_directa_sin_sobrescribir_user_agent_en_cffi(self):
        pdp_html = """
        <html><script id="__NEXT_DATA__" type="application/json">
        {"props": {"pageProps": {"detailProps": {"data": {"product": {
            "name": "Perfume Dior Sauvage EDP 100 ml",
            "variants": [
                {
                    "sku": "SKU100",
                    "definingAttribute": [{"identifier": "contenido_perfume", "value": "100 ml"}],
                    "price": {"sale": {"valueNumber": 124990}, "master": {"valueNumber": 149990}},
                    "stock": true,
                    "notBuyable": false,
                    "notSelectable": false,
                    "statusUI": "Disponible"
                }
            ]
        }}}}}}
        </script></html>
        """
        mock_cffi_sess = MagicMock()
        mock_cffi_sess.get.return_value = MagicMock(status_code=200, text=pdp_html)
        mock_cffi_mod = MagicMock()
        mock_cffi_mod.Session.return_value = mock_cffi_sess

        with patch.object(sp, "curl_requests", mock_cffi_mod):
            res = sp.extraer_variedades_ripley(
                session=MagicMock(),
                url_directa="https://simple.ripley.cl/perfume-dior-sauvage-edp-100-ml-2000p",
                perfume_nombre="Sauvage",
                marca="Dior",
                concentracion="Eau de Parfum",
                volumen_ml_defecto=100,
            )

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["precio_actual"], 124990)
        # Solo debió realizar 1 petición directa al PDP (sin golpear /search/)
        self.assertEqual(mock_cffi_sess.get.call_count, 1)
        called_url = mock_cffi_sess.get.call_args.args[0]
        called_headers = mock_cffi_sess.get.call_args.kwargs.get("headers", {})
        self.assertEqual(called_url, "https://simple.ripley.cl/perfume-dior-sauvage-edp-100-ml-2000p")
        self.assertNotIn("User-Agent", called_headers)

    def test_08_workflows_no_contienen_commits_skip_ci_en_main(self):
        wf_dir = REPO_ROOT / ".github" / "workflows"
        for yml in wf_dir.glob("*.yml"):
            contenido = yml.read_text(encoding="utf-8")
            self.assertNotIn("[skip ci]", contenido, f"{yml.name} no debe hacer commits [skip ci] con GITHUB_TOKEN")
            self.assertNotIn("git push origin main", contenido, f"{yml.name} no debe sobrescribir main con bot commits")

    def test_09_reintento_automatico_ante_http_503_transitorio_de_supabase(self):
        import APP.backend.database as db_mod

        intentos = {"n": 0}

        def _op_inestable():
            intentos["n"] += 1
            if intentos["n"] < 3:
                raise RuntimeError("{'message': 'Service Unavailable', 'code': '503', 'details': 'Service temporarily unavailable.'}")
            return {"ok": True}

        with patch.object(db_mod.time, "sleep"):
            res = db_mod._ejecutar_supabase_resiliente(_op_inestable, etiqueta="test_rpc_503", max_intentos=4)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(intentos["n"], 3)


if __name__ == "__main__":
    unittest.main()
