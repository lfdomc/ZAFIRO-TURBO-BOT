-- Retroalimentación 👍/👎 de las respuestas del bot (app/feedback.py).
-- Una fila por respuesta del bot; se crea sin calificar y se completa cuando
-- la persona que atiende toca 👍/👎 en Telegram. Idempotente: se puede correr
-- más de una vez.

create table if not exists public.respuestas_feedback (
  id                   bigint generated always as identity primary key,
  creado_en            timestamptz not null default now(),
  telegram_id          text not null,
  chat_id              bigint not null,
  historial_message_id bigint,            -- message_id de la respuesta del bot en Telegram
  prompt_message_id    bigint,            -- message_id del pedido "¿cómo debió ser la respuesta?"
  property_id          text,
  unit_id              text,
  pregunta             text not null,
  respuesta_bot        text not null,
  confianza            text,
  tipo_consulta        text,
  calificacion         text check (calificacion in ('buena', 'mala')),
  motivo               text check (motivo in ('dato_incorrecto', 'dato_faltante', 'tono')),
  respuesta_sugerida   text,
  calificado_en        timestamptz,
  estado               text not null default 'pendiente' check (estado in ('pendiente', 'revisada', 'en_ficha'))
);

create index if not exists respuestas_feedback_creado_en_idx on public.respuestas_feedback (creado_en desc);
create index if not exists respuestas_feedback_historial_msg_idx on public.respuestas_feedback (historial_message_id);
create index if not exists respuestas_feedback_prompt_msg_idx on public.respuestas_feedback (prompt_message_id);

-- Solo el backend (service role) lee y escribe: RLS activa y sin políticas.
alter table public.respuestas_feedback enable row level security;
