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

-- Registros que llenan los huéspedes (llegan por correo desde Zafiro PM): nombres, documentos, placa, teléfono.
-- Datos sensibles: solo el backend (service role) los lee; RLS activa y sin políticas.
-- Se borran 7 días después de la fecha de entrada; los de huéspedes que aún no entran se conservan. La clave es "<property>|<unit>|<entrada>|<salida>".
create table if not exists public.registros_huespedes (
  clave       text primary key,
  property_id text not null default '',
  unit_id     text not null default '',
  casa        text not null,
  entrada     date not null,
  salida      date not null,
  recibido_en timestamptz not null,
  datos       jsonb not null default '{}'::jsonb
);

create index if not exists registros_huespedes_entrada_idx on public.registros_huespedes (entrada);
create index if not exists registros_huespedes_salida_idx on public.registros_huespedes (salida);

alter table public.registros_huespedes enable row level security;

-- Pagos pendientes: avisos «Falta el pago · casa · huésped · llega en N días» que manda Zafiro PM por correo.
-- Datos sensibles (nombre y monto): solo el backend (service role) los lee; RLS activa y sin políticas.
-- Se dejan de mostrar 3 días después de la entrada. La clave es "pago|<property>|<unit>|<entrada>|<huésped>".
create table if not exists public.pagos_pendientes (
  clave       text primary key,
  property_id text not null default '',
  unit_id     text not null default '',
  casa        text not null,
  huesped     text not null default '',
  entrada     date not null,
  monto       numeric,
  moneda      text not null default '',
  canal       text not null default '',
  recibido_en timestamptz not null
);

create index if not exists pagos_pendientes_entrada_idx on public.pagos_pendientes (entrada);

alter table public.pagos_pendientes enable row level security;

-- Avisos del correo de Zafiro PM: correos sin identificar o «Falta la entrada…». Solo se guarda el asunto y la fecha (nunca el cuerpo).
-- RLS activa y sin políticas: solo el backend (service role) los lee. Se borran a los 14 días.
create table if not exists public.avisos_correo (
  clave       text primary key,
  tipo        text not null,
  asunto      text not null,
  recibido_en timestamptz not null
);

create index if not exists avisos_correo_recibido_idx on public.avisos_correo (recibido_en);

alter table public.avisos_correo enable row level security;
