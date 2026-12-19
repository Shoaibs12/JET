-- BRICK 6 — JET Supabase sync schema.
--
-- Run this once in the Supabase SQL editor for YOUR project, then put in .env:
--   SUPABASE_URL=https://<project-ref>.supabase.co
--   SUPABASE_KEY=<anon key>            (never the service_role key on devices)
--   SYNC_PASSPHRASE=<long passphrase, same on laptop + phone, never uploaded>
--
-- Privacy model: payloads are encrypted on-device (AES-256-GCM, key derived
-- from SYNC_PASSPHRASE) BEFORE upload. This table only stores ciphertext
-- envelopes plus routing metadata. Raw audio, voiceprints, files/paths and
-- API keys are denylisted client-side in core/sync.py and never reach here.
-- Even a full database leak reveals only: which collections exist, record
-- counts, timestamps and device ids — not contents.

create table if not exists public.jet_sync_records (
    collection  text        not null check (collection in
                    ('facts','reminders','routines','settings','summaries','commands')),
    record_id   text        not null,
    updated_at  double precision not null,  -- epoch seconds, LWW clock
    device_id   text        not null,
    deleted     boolean     not null default false,  -- tombstone
    envelope    jsonb       not null,       -- {v,alg,kdf,iterations,salt,nonce,ciphertext}
    primary key (collection, record_id)
);

create index if not exists jet_sync_records_updated_idx
    on public.jet_sync_records (updated_at);

-- Row Level Security -------------------------------------------------------
-- RLS is ON. The policies below are the single-user starting point: the anon
-- key (which ships in .env / the phone app) can read/write sync rows, and
-- confidentiality comes from client-side encryption, not from RLS.
--
-- HARDENING (recommended once Android sign-in exists): enable Supabase Auth,
-- add `owner uuid not null default auth.uid()`, and replace these policies
-- with `using (owner = auth.uid()) with check (owner = auth.uid())` so a
-- leaked anon key alone grants nothing. Until then: treat SUPABASE_KEY like
-- a password, keep the project URL private, and rely on SYNC_PASSPHRASE —
-- rotating the passphrase requires re-pushing records (old ciphertext
-- becomes unreadable, which is the point).
alter table public.jet_sync_records enable row level security;

drop policy if exists "jet sync anon select" on public.jet_sync_records;
create policy "jet sync anon select"
    on public.jet_sync_records for select
    to anon using (true);

drop policy if exists "jet sync anon insert" on public.jet_sync_records;
create policy "jet sync anon insert"
    on public.jet_sync_records for insert
    to anon with check (true);

drop policy if exists "jet sync anon update" on public.jet_sync_records;
create policy "jet sync anon update"
    on public.jet_sync_records for update
    to anon using (true) with check (true);

-- No delete policy on purpose: deletions travel as tombstones
-- (deleted = true) so last-writer-wins can resolve them on every device.
-- Periodically purge old tombstones manually if desired:
--   delete from public.jet_sync_records
--   where deleted and updated_at < extract(epoch from now()) - 7776000; -- 90d
