-- Nothing ever wrote a title, so the column only held NULLs. 0003 did the same
-- for the other columns the runtime does not use.
alter table session drop column if exists title;
