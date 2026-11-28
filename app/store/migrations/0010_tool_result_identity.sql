-- A tool call owns its result: retrying an append must not write it twice.

create unique index if not exists entry_tool_call_key
    on entry (session_id, (payload->>'tool_call_id'))
    where kind = 'toolResult';
