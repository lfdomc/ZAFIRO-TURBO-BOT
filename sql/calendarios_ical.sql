-- Multicalendario (app/ical_calendarios.py).
-- Una fila por enlace iCal (Airbnb, Booking, VRBO...). Una casa puede tener varios.
-- El enlace es una llave de lectura del calendario: solo el backend (service role)
-- accede a esta tabla; RLS activa y sin políticas. Idempotente.

create table if not exists public.calendarios_ical (
  id             bigint generated always as identity primary key,
  creado_en      timestamptz not null default now(),
  property_id    text not null,
  origen         text not null default 'Airbnb',
  url            text not null,
  activo         boolean not null default true,
  eventos        jsonb not null default '[]'::jsonb,   -- última lectura, ya normalizada
  ultima_lectura timestamptz,
  ultimo_error   text,
  unique (property_id, url)
);

create index if not exists calendarios_ical_property_idx on public.calendarios_ical (property_id);

alter table public.calendarios_ical enable row level security;
