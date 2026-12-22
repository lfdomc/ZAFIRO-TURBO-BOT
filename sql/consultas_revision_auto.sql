-- Revisión automática de "Por revisar" (Dashboard).
-- Guarda, por cada consulta del historial, si la información actual ya la contesta.
-- Seguro de correr varias veces. Sin esta tabla el app funciona igual (todo sigue "por revisar").
create table if not exists public.consultas_revision_auto (
    historial_id bigint primary key,
    resultado    text not null check (resultado in ('resuelta', 'pendiente', 'sin_casa')),
    property_id  text,
    evidencia    text,
    revisado_en  timestamptz not null default now(),
    fijada       boolean not null default false  -- true = reabierta a mano: no se vuelve a dar por resuelta sola
);

create index if not exists consultas_revision_auto_resultado_idx
    on public.consultas_revision_auto (resultado);

-- El backend usa la service key; sin políticas, nadie más puede leer ni escribir.
alter table public.consultas_revision_auto enable row level security;
