-- Storage for a session's tree and for the events that describe how it was
-- built. Both live in the same database, and nothing else does.
--
-- `session` and `entry` are the transcript: they must survive a crash, and a
-- write that fails is an error the run reports. `run_event` is a log: it is
-- written in batches, best effort, and losing a row costs detail, not truth.

create table if not exists session (
    id                text primary key,
    agent             text not null,
    model             text,
    title             text,
    parent_session_id text references session (id) on delete set null,
    -- Where the next message is attached. Not "the leaf": a tree can have many
    -- leaves, and this names the one that is the end of the conversation now.
    -- No foreign key: session -> entry and entry -> session would be a cycle,
    -- and this pointer is only ever written by the store that just wrote the
    -- entry it names.
    current_entry_id  text,
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now()
);

create table if not exists entry (
    id         text primary key,
    session_id text not null references session (id) on delete cascade,
    -- Cascading on the parent keeps a subtree delete from tripping over the
    -- order rows are removed in.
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
