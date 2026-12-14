# -*- coding: utf-8 -*-
"""
PerfumeTrending.cl — Disparador Puntual de Workflows CI (`workflow_dispatch`)
=============================================================================
Propósito:
Evita los retrasos de 12 a 17 horas de la cola `on: schedule` gratuita de GitHub
Actions disparando los workflows nocturnos vía API REST (`workflow_dispatch`),
la cual recibe prioridad interactiva en GitHub y arranca los runners en < 10s.

Seguridad:
  - Cero credenciales hardcodeadas en código o disco.
  - Lee `SUPABASE_URL` y `SUPABASE_SERVICE_ROLE_KEY`/`SUPABASE_KEY` desde variables
    de entorno o desde `APP/.streamlit/secrets.toml` (gitignored).
  - Obtiene el token OAuth/PAT de GitHub desde `GITHUB_PAT_ACTIONS` / `GITHUB_TOKEN`
    o de forma segura desde Windows/Git Credential Manager (`git credential fill`).

Funcionamiento:
  1. Verifica en Supabase `scraping_runs` si el ciclo diario de Descubrimiento
     (`descubrimiento_catalogo.yml`) y/o Actualización de Precios (`scraper_nocturno.yml`)
     ya se ejecutó dentro de la ventana de frescura (`--horas-ventana`, default 15h).
  2. Verifica en la API de GitHub Actions que el workflow no esté ya `in_progress` o `queued`.
  3. Si falta ejecutar hoy (o si se pasa `--force`), envía el `POST .../dispatches`
     sobre la rama `main`.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[3]
APP_DIR = REPO_ROOT / "APP"
for _p in (str(APP_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from backend.mantenimiento.verificar_ventana_cron import decidir_ejecucion_ventana

GITHUB_REPO = "nocturnalboulevardsuite/PerfumeTrending.cl"

WORKFLOWS_DIARIOS: Dict[str, Dict[str, Any]] = {
    "descubrimiento": {
        "archivo": "descubrimiento_catalogo.yml",
        "horas_ventana": 15.0,
        "inputs": {},
    },
    "precios": {
        "archivo": "scraper_nocturno.yml",
        "horas_ventana": 15.0,
        "inputs": {},
    },
}


def cargar_credenciales_supabase_locales() -> Tuple[str, str]:
    """Obtiene SUPABASE_URL y SUPABASE_KEY desde entorno o secrets.toml local (gitignored)."""
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY") or "").strip()
    if url and key:
        return url, key

    try:
        import toml  # type: ignore

        for cand in (APP_DIR / ".streamlit" / "secrets.toml", REPO_ROOT / ".streamlit" / "secrets.toml"):
            if cand.exists():
                sec = toml.load(cand)
                url = url or str(sec.get("SUPABASE_URL") or "").strip()
                key = key or str(sec.get("SUPABASE_SERVICE_ROLE_KEY") or sec.get("SUPABASE_KEY") or "").strip()
                if url and key:
                    return url, key
    except Exception:
        pass
    return url, key


def obtener_token_github() -> str:
    """
    Recupera el token de GitHub sin almacenarlo en archivos del proyecto:
    1) Variable de entorno `GITHUB_PAT_ACTIONS` o `GITHUB_TOKEN`.
    2) Almacén seguro del sistema operativo vía `git credential fill`.
    """
    for env_key in ("GITHUB_PAT_ACTIONS", "GITHUB_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val

    try:
        proc = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("password="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def hay_corrida_activa_en_github(token: str, workflow_file: str, timeout: int = 12) -> bool:
    """Verifica en la API de GitHub si el workflow ya tiene una ejecución `queued` o `in_progress`."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{workflow_file}/runs?per_page=5"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "PerfumeTrending-PunctualDispatcher/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        for run in data.get("workflow_runs", []) or []:
            if run.get("status") in ("queued", "in_progress", "waiting", "pending"):
                return True
    return False


def disparar_workflow_github(
    token: str,
    workflow_file: str,
    ref: str = "main",
    inputs: Optional[Dict[str, str]] = None,
    timeout: int = 12,
) -> int:
    """Envía POST `workflow_dispatch` a GitHub Actions. Retorna código HTTP (204 = éxito)."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{workflow_file}/dispatches"
    payload: Dict[str, Any] = {"ref": ref}
    if inputs:
        payload["inputs"] = inputs
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "PerfumeTrending-PunctualDispatcher/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status)


def ejecutar_disparador(
    flujos: List[str],
    horas_ventana: Optional[float] = None,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, str]:
    """Evalúa y dispara puntualmente los workflows indicados si aún no corrieron hoy."""
    token = obtener_token_github()
    if not token:
        raise RuntimeError("No se encontró token de GitHub en entorno ni en Git Credential Manager.")

    sb_url, sb_key = cargar_credenciales_supabase_locales()
    resultados: Dict[str, str] = {}

    for nombre in flujos:
        cfg = WORKFLOWS_DIARIOS[nombre]
        wf_file = cfg["archivo"]
        ventana = horas_ventana if horas_ventana is not None else float(cfg["horas_ventana"])

        if not force:
            debe_correr, motivo = decidir_ejecucion_ventana(
                tipo=nombre,
                evento="schedule",
                horas_ventana=ventana,
                supabase_url=sb_url,
                supabase_key=sb_key,
            )
            if not debe_correr:
                resultados[nombre] = f"OMITIDO_AL_DIA: {motivo}"
                continue

        if hay_corrida_activa_en_github(token, wf_file):
            resultados[nombre] = f"OMITIDO_EN_EJECUCION: {wf_file} ya está activo o en cola en GitHub Actions."
            continue

        if dry_run:
            resultados[nombre] = f"DRY_RUN_DISPARARIA: {wf_file} (ref=main)"
            continue

        status_http = disparar_workflow_github(
            token=token,
            workflow_file=wf_file,
            ref="main",
            inputs=cfg.get("inputs") or None,
        )
        resultados[nombre] = f"DISPARADO_OK (HTTP {status_http}): {wf_file}"

    return resultados


def main() -> None:
    parser = argparse.ArgumentParser(description="Disparador puntual de workflows nocturnos vía GitHub REST API.")
    parser.add_argument(
        "--flujos",
        type=str,
        default="descubrimiento,precios",
        help="Flujos separados por coma: descubrimiento,precios (default: ambos).",
    )
    parser.add_argument(
        "--horas-ventana",
        type=float,
        default=None,
        help="Sobrescribe horas de frescura en Supabase antes de disparar.",
    )
    parser.add_argument("--force", action="store_true", help="Dispara aunque ya exista corrida reciente hoy.")
    parser.add_argument("--dry-run", action="store_true", help="Solo evalúa sin enviar POST a GitHub.")
    args = parser.parse_args()

    flujos_sel = [f.strip().lower() for f in args.flujos.split(",") if f.strip().lower() in WORKFLOWS_DIARIOS]
    if not flujos_sel:
        print("Ningún flujo válido seleccionado. Opciones: descubrimiento, precios")
        sys.exit(1)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    log_path = APP_DIR / "data" / "disparador_puntual.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        res = ejecutar_disparador(
            flujos=flujos_sel,
            horas_ventana=args.horas_ventana,
            force=args.force,
            dry_run=args.dry_run,
        )
        for k, msg in res.items():
            linea = f"[{ts}] [{k}] {msg}"
            print(linea)
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(linea + "\n")
    except Exception as exc:
        err_line = f"[{ts}] [ERROR] {exc}"
        print(err_line, file=sys.stderr)
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(err_line + "\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
