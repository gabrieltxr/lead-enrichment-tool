-- Usuário só de leitura para o Power BI: enxerga as views do schema painel e
-- nada mais (nem a auditoria, nem a fila de eventos).
--
-- Rode uma vez, como dono do banco, trocando a senha:
--   psql "$DATABASE_URL" -v senha="'troque-esta-senha'" -f docs/sql/usuario_painel.sql
-- No docker compose:
--   docker compose exec -T db psql -U leads -d leads -v senha="'troque-esta-senha'" < docs/sql/usuario_painel.sql

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'painel_leitura') THEN
        CREATE ROLE painel_leitura LOGIN;
    END IF;
END
$$;

ALTER ROLE painel_leitura WITH LOGIN PASSWORD :senha;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM painel_leitura;
REVOKE CREATE ON SCHEMA public FROM painel_leitura;
GRANT USAGE ON SCHEMA painel TO painel_leitura;
GRANT SELECT ON ALL TABLES IN SCHEMA painel TO painel_leitura;
-- Views criadas por migrações futuras também ficam visíveis.
ALTER DEFAULT PRIVILEGES IN SCHEMA painel GRANT SELECT ON TABLES TO painel_leitura;
