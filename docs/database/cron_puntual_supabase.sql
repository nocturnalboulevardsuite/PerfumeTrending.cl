-- =============================================================================
-- PerfumeTrending.cl — Disparador Puntual desde Supabase (pg_cron + pg_net)
-- =============================================================================
-- ¿Por qué existe este script opcional?
-- En repositorios gratuitos de GitHub, el evento nativo `on: schedule` entra en
-- una cola global de baja prioridad sin garantía de puntualidad (pudiendo sufrir
-- retrasos de varias horas cuando los runners compartidos de GitHub están saturados).
-- En cambio, disparar `workflow_dispatch` vía API REST de GitHub arranca los
-- workflows en < 5 segundos a la hora exacta.
--
-- Instrucciones (Opcional, en el SQL Editor de Supabase):
-- 1. Habilitar extensiones `pg_cron` y `pg_net` en Database -> Extensions.
-- 2. Crear un Fine-Grained Personal Access Token en GitHub con permiso
--    `Actions: Read and write` sobre `nocturnalboulevardsuite/PerfumeTrending.cl`
--    y reemplazar `<GITHUB_PAT_ACTIONS>` abajo (o guardarlo en `vault.secrets`).
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pg_net;

-- 1) Búsqueda Autónoma de Nuevos Perfumes: 05:23 UTC (02:23 AM Chile UTC-3)
SELECT cron.schedule(
    'perfumetrending-busqueda-diaria',
    '23 5 * * *',
    $$
    SELECT net.http_post(
        url := 'https://api.github.com/repos/nocturnalboulevardsuite/PerfumeTrending.cl/actions/workflows/descubrimiento_catalogo.yml/dispatches',
        headers := jsonb_build_object(
            'Accept', 'application/vnd.github+json',
            'Authorization', 'Bearer <GITHUB_PAT_ACTIONS>',
            'X-GitHub-Api-Version', '2022-11-28',
            'Content-Type', 'application/json'
        ),
        body := '{"ref":"main"}'::jsonb
    );
    $$
);

-- 2) Actualización Nocturna de Precios y Stock (4 Shards): 06:17 UTC (03:17 AM Chile UTC-3)
SELECT cron.schedule(
    'perfumetrending-actualizacion-nocturna',
    '17 6 * * *',
    $$
    SELECT net.http_post(
        url := 'https://api.github.com/repos/nocturnalboulevardsuite/PerfumeTrending.cl/actions/workflows/scraper_nocturno.yml/dispatches',
        headers := jsonb_build_object(
            'Accept', 'application/vnd.github+json',
            'Authorization', 'Bearer <GITHUB_PAT_ACTIONS>',
            'X-GitHub-Api-Version', '2022-11-28',
            'Content-Type', 'application/json'
        ),
        body := '{"ref":"main","inputs":{"discover":"false"}}'::jsonb
    );
    $$
);
