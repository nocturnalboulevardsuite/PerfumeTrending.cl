# -*- coding: utf-8 -*-
"""
PerfumeTrending.cl — Guardia de Idempotencia para Ventanas Cron en GitHub Actions
=================================================================================
Propósito:
Permite definir múltiples ventanas `on: schedule` redundantes por día en los
workflows de GitHub Actions (para absorber atrasos o descartes de la cola cron
compartida de GitHub) garantizando que cada proceso ETL se ejecute **como máximo
una vez por ciclo**.

Características clave:
  1. Utiliza exclusivamente la librería estándar de Python (`urllib.request`,
     `json`, `datetime`), por lo que corre en < 2 segundos en un job preflight
     sin requerir `pip install -r requirements.txt`.
  2. Cuando el evento es `workflow_dispatch` (ejecución manual o disparador
     puntual externo), autoriza siempre la ejecución (`ejecutar=true`).
  3. Cuando el evento es `schedule`, consulta la tabla `scraping_runs` en
     Supabase vía PostgREST: si ya existe un ciclo completado dentro de la
     ventana de frescura (`--horas-ventana`), emite `ejecutar=false` en
     `$GITHUB_OUTPUT` para omitir limpiamente los jobs redundantes.
  4. Política *fail-open*: ante cualquier error transitorio de red hacia
     Supabase, autoriza la ejecución (`ejecutar=true`) para nunca perder un ciclo.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

# Mapeo canónico entre el identificador lógico del workflow y `scraping_runs.tipo_scraper`
MAPA_TIPOS_SCRAPER: Dict[str, Dict[str, Any]] = {
    "precios": {
        "tipo_scraper": "Scraper Periódico Precios y Stock",
        "horas_defecto": 15.0,
        # Un ciclo nocturno de 4 shards registra >= 4 rotaciones completadas
        "min_corridas_completadas": 4,
    },
    "descubrimiento": {
        "tipo_scraper": "Descubrimiento Autónomo Multitienda",
        "horas_defecto": 15.0,
        "min_corridas_completadas": 1,
    },
    "auditoria_enlaces": {
        "tipo_scraper": "Auditoría Continua de Enlaces (Histéresis 2-Strike)",
        "horas_defecto": 120.0,
        "min_corridas_completadas": 1,
    },
}


def consultar_corridas_recientes_postgrest(
    supabase_url: str,
    supabase_key: str,
    tipo_scraper: str,
    desde_iso: str,
    timeout: int = 10,
) -> List[Dict[str, Any]]:
    """
    Consulta `scraping_runs` mediante la API REST nativa de Supabase (PostgREST)
    usando únicamente `urllib.request` de la librería estándar.
    """
    base = supabase_url.rstrip("/")
    params = urllib.parse.urlencode(
        {
            "select": "id,tipo_scraper,estado,fecha_inicio,fecha_fin,created_at",
            "tipo_scraper": f"eq.{tipo_scraper}",
            "created_at": f"gte.{desde_iso}",
            "order": "id.desc",
            "limit": "30",
        }
    )
    url = f"{base}/rest/v1/scraping_runs?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "apikey": supabase_key,
            "Authorization": f"Bearer {supabase_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, list) else []


def decidir_ejecucion_ventana(
    tipo: str,
    evento: str,
    horas_ventana: Optional[float] = None,
    supabase_url: Optional[str] = None,
    supabase_key: Optional[str] = None,
    ahora_utc: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """
    Evalúa si corresponde ejecutar el workflow actual.
    Retorna `(ejecutar: bool, motivo: str)`.
    """
    cfg = MAPA_TIPOS_SCRAPER.get(tipo)
    if not cfg:
        return True, f"Tipo '{tipo}' no reconocido; se autoriza ejecución por seguridad."

    ev_norm = (evento or "").strip().lower()
    if ev_norm != "schedule":
        return True, f"Evento '{evento or 'manual'}' (no cron): ejecución directa autorizada."

    url_sb = (supabase_url or os.environ.get("SUPABASE_URL") or "").strip()
    key_sb = (
        supabase_key
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_KEY")
        or ""
    ).strip()

    if not url_sb or not key_sb:
        return True, "Credenciales Supabase no disponibles en preflight; fail-open activado."

    horas = float(horas_ventana if horas_ventana is not None else cfg["horas_defecto"])
    now_dt = ahora_utc or datetime.now(timezone.utc)
    cutoff_dt = now_dt - timedelta(hours=horas)
    cutoff_en_curso_dt = now_dt - timedelta(hours=2.5)

    try:
        filas = consultar_corridas_recientes_postgrest(
            supabase_url=url_sb,
            supabase_key=key_sb,
            tipo_scraper=cfg["tipo_scraper"],
            desde_iso=cutoff_dt.isoformat(),
        )
    except Exception as exc:
        return True, f"Aviso consultando Supabase en preflight ({exc}); fail-open activado."

    completadas = [
        r for r in filas
        if str(r.get("estado") or "").strip().lower() in ("exitoso", "completado", "degradado")
    ]
    en_curso = [
        r for r in filas
        if str(r.get("estado") or "").strip().lower() in ("iniciado", "en_progreso")
        and str(r.get("created_at") or "") >= cutoff_en_curso_dt.isoformat()
    ]

    min_req = int(cfg["min_corridas_completadas"])
    if len(completadas) >= min_req:
        ultima_fecha = completadas[0].get("fecha_fin") or completadas[0].get("created_at")
        return (
            False,
            f"Ciclo '{cfg['tipo_scraper']}' ya completado en las últimas {horas:.1f}h "
            f"({len(completadas)} lote(s) exitosos, último: {ultima_fecha}). Se omite ventana cron redundante.",
        )

    if en_curso:
        return (
            False,
            f"Ciclo '{cfg['tipo_scraper']}' actualmente en ejecución ({len(en_curso)} lote(s) activos). "
            "Se omite ventana cron solapada.",
        )

    return (
        True,
        f"Sin ciclo completo de '{cfg['tipo_scraper']}' en las últimas {horas:.1f}h "
        f"(lotes encontrados: {len(completadas)}/{min_req}). Ejecución autorizada.",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Verifica idempotencia de ventanas cron contra Supabase.")
    parser.add_argument(
        "--tipo",
        choices=sorted(MAPA_TIPOS_SCRAPER.keys()),
        required=True,
        help="Tipo de flujo ETL a verificar.",
    )
    parser.add_argument(
        "--evento",
        type=str,
        default=os.environ.get("GITHUB_EVENT_NAME", "manual"),
        help="Nombre del evento GitHub Actions (schedule, workflow_dispatch, etc.).",
    )
    parser.add_argument(
        "--horas-ventana",
        type=float,
        default=None,
        help="Horas hacia atrás para considerar que el ciclo ya fue completado.",
    )
    args = parser.parse_args()

    ejecutar, motivo = decidir_ejecucion_ventana(
        tipo=args.tipo,
        evento=args.evento,
        horas_ventana=args.horas_ventana,
    )
    valor_out = "true" if ejecutar else "false"
    print(f"[PREFLIGHT CRON] tipo={args.tipo} | evento={args.evento} | ejecutar={valor_out}")
    print(f"[PREFLIGHT CRON] Motivo: {motivo}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"ejecutar={valor_out}\n")

    gh_sum = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_sum:
        icono = "🟢 Ejecutando ciclo ETL" if ejecutar else "⏭️ Ventana redundante omitida (ciclo al día)"
        with open(gh_sum, "a", encoding="utf-8") as fs:
            fs.write(
                f"### Control de Ventana Programada (`{args.tipo}`)\n"
                f"- **Estado:** {icono}\n"
                f"- **Evento:** `{args.evento}`\n"
                f"- **Detalle:** {motivo}\n\n"
            )

    sys.exit(0)


if __name__ == "__main__":
    main()
