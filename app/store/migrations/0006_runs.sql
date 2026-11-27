create table if not exists run (
    id            text primary key,
    session_id    text not null,
    status        text not null,
    last_seq      integer not null,
    started_at    timestamptz not null,
    updated_at    timestamptz not null default now(),
    finished_at   timestamptz,
    stop_reason   text,
    error_message text,
    check (status in ('running', 'completed', 'failed', 'cancelled')),
    check (last_seq > 0)
);

create index if not exists run_session_idx on run (session_id, started_at desc);
create index if not exists run_status_idx on run (status, started_at desc);
