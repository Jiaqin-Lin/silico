-- One writer per session, and the durable steering/follow-up queue that
-- belongs to the run holding it.

create table if not exists session_lease (
    session_id text primary key references session (id) on delete cascade,
    holder     text not null,
    epoch      bigint not null,
    expires_at timestamptz not null,
    updated_at timestamptz not null default now(),
    check (epoch > 0)
);

create index if not exists session_lease_expiry_idx
    on session_lease (expires_at);

create table if not exists input_queue (
    id          text primary key,
    session_id  text not null references session (id) on delete cascade,
    kind        text not null,
    epoch       bigint not null,
    content     text not null,
    enqueued_at timestamptz not null default now(),
    taken_at    timestamptz,
    ord         bigint generated always as identity,
    constraint input_queue_kind_check check (kind in ('steering', 'follow_up')),
    constraint input_queue_epoch_check check (epoch > 0)
);

create index if not exists input_queue_open_idx
    on input_queue (session_id, kind, epoch, ord)
    where taken_at is null;

create index if not exists input_queue_session_idx
    on input_queue (session_id, ord);
