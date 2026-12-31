-- Multicalendario (app/ical_calendarios.py).
-- Una fila por enlace iCal (Airbnb, Booking, VRBO...) de una unidad. Una unidad puede tener varios.
-- El enlace es una llave de lectura del calendario: solo el backend (service role)
-- accede a esta tabla; RLS activa y sin políticas. Idempotente.

create table if not exists public.calendarios_ical (
  id             bigint generated always as identity primary key,
  creado_en      timestamptz not null default now(),
  property_id    text not null,
  unit_id        text not null default '',              -- '' si la propiedad tiene una sola unidad
  origen         text not null default 'Airbnb',
  url            text not null,
  activo         boolean not null default true,
  eventos        jsonb not null default '[]'::jsonb,   -- última lectura, ya normalizada
  ultima_lectura timestamptz,
  ultimo_error   text,
  unique (property_id, unit_id, url)
);

create index if not exists calendarios_ical_property_idx on public.calendarios_ical (property_id, unit_id);

alter table public.calendarios_ical enable row level security;

-- Foto de las reservas del portal de Zafiro PM (para las casas sin enlace iCal).
-- Una sola fila (id = 1) que se reemplaza en cada carga. Contiene nombres de huéspedes:
-- solo el backend (service role) la lee; RLS activa y sin políticas.
create table if not exists public.calendario_foto (
  id           int primary key check (id = 1),
  capturado_en timestamptz not null,
  reservas     jsonb not null default '[]'::jsonb
);

alter table public.calendario_foto enable row level security;

-- Entradas del día marcadas como atendidas (se comparten entre todos los navegadores).
-- La clave es "<día>|<property_id>|<unit_id>|<fin de la estadía>". Solo la usa el backend; RLS activa y sin políticas.
create table if not exists public.entradas_hechas (
  clave      text primary key,
  dia        date not null,
  marcado_en timestamptz not null default now()
);

create index if not exists entradas_hechas_dia_idx on public.entradas_hechas (dia);

alter table public.entradas_hechas enable row level security;
