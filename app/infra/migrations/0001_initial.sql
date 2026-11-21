create table if not exists session (
    id                text primary key,
    agent             text not null,
    model             text,
    title             text,
    parent_session_id text references session (id) on delete set null,
    current_entry_id  text,
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now()
);

create table if not exists entry (
    id         text primary key,
    session_id text not null references session (id) on delete cascade,
    parent_id  text references entry (id) on delete cascade,
    kind       text not null,
    payload    jsonb not null,
    created_at timestamptz not null
);

create table if not exists run_event (
    id         text primary key,
    session_id text not null,
    run_id     text not null,
    seq        integer not null,
    type       text not null,
    payload    jsonb not null,
    created_at timestamptz not null
);

create index if not exists session_updated_idx
    on session (updated_at desc);
create index if not exists entry_session_idx
    on entry (session_id, created_at);
create index if not exists entry_parent_idx
    on entry (parent_id);
create index if not exists entry_payload_idx
    on entry using gin (payload jsonb_path_ops);
create index if not exists run_event_session_idx
    on run_event (session_id, created_at);
create index if not exists run_event_run_idx
    on run_event (run_id, seq);
create index if not exists run_event_type_idx
    on run_event (type);
