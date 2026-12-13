create table if not exists public.voice_rules (
 id uuid primary key default gen_random_uuid(),
 guild_id text not null,
 name text not null check (char_length(name) between 1 and 100),
 trigger_id text,
 targets text[] not null default '{}',
 continuous boolean not null default false,
 enabled boolean not null default false,
 created_by text not null,
 updated_at timestamptz not null default now(),
 check (cardinality(targets) <= 75),
 check (not enabled or cardinality(targets) > 0)
);
alter table public.voice_rules enable row level security;
revoke all on public.voice_rules from anon, authenticated;
create index if not exists voice_rules_guild_idx on public.voice_rules(guild_id);
-- Access exclusively through a trusted backend that verifies Discord administrator permissions.
