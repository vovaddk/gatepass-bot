-- Times are always passed in by the application, so tests control the clock.

create table people (
    id            bigint primary key,              -- Telegram user id
    name          text        not null,
    username      text,
    locale        text        not null default 'en' check (locale in ('en', 'uk')),
    locale_chosen boolean     not null default false,
    blocked_at    timestamptz,                     -- the person blocked the bot
    terms_version integer,
    terms_at      timestamptz,
    awaiting      text check (awaiting in ('support', 'promo')),
    promo_code    text,                            -- chosen, not used yet
    created_at    timestamptz not null
);

create table terms (
    version    integer generated always as identity primary key,
    body_en    text        not null,
    body_uk    text        not null,
    created_at timestamptz not null
);

create table chats (
    id            bigint generated always as identity primary key,
    telegram_id   bigint      not null unique,
    title         text        not null,
    kind          text        not null check (kind in ('channel', 'supergroup')),
    state         text        not null check (state in ('linked', 'unlinked')),
    -- Grows with every linking. A reply that belongs to an older number is ignored.
    link_no       integer     not null default 1,
    can_invite    boolean     not null,
    can_restrict  boolean     not null,
    removal_limit integer     not null default 20 check (removal_limit between 1 and 10000),
    linked_at     timestamptz not null,
    unlinked_at   timestamptz
);

create table plans (
    id             bigint generated always as identity primary key,
    name_en        text        not null check (length(name_en) between 1 and 32),
    name_uk        text        not null check (length(name_uk) between 1 and 32),
    about_en       text        not null check (length(about_en) between 1 and 255),
    about_uk       text        not null check (length(about_uk) between 1 and 255),
    stars          integer     not null check (stars between 1 and 100000),
    days           integer check (days between 1 and 3650),   -- null: for life
    recurring      boolean     not null default false,
    trial_days     integer     not null default 0 check (trial_days between 0 and 90),
    grace_days     integer     not null default 3 check (grace_days between 0 and 30),
    active         boolean     not null default true,
    position       integer     not null default 0,
    created_at     timestamptz not null,
    -- Telegram renews Stars subscriptions every 30 days and caps them at 10000 Stars.
    constraint recurring_is_monthly
        check (not recurring or (days is not null and days = 30 and stars <= 10000 and grace_days >= 1))
);

create table plan_chats (
    plan_id bigint not null references plans,
    chat_id bigint not null references chats,
    primary key (plan_id, chat_id)
);
create index plan_chats_by_chat on plan_chats (chat_id);

create table promos (
    id          bigint generated always as identity primary key,
    code        text        not null unique check (code ~ '^[A-Z0-9-]{3,24}$'),
    effect      text        not null check (effect in ('percent', 'days')),
    amount      integer     not null,
    plan_id     bigint references plans,           -- null: any plan
    max_uses    integer check (max_uses > 0),      -- null: no limit
    valid_until timestamptz,
    active      boolean     not null default true,
    created_at  timestamptz not null,
    constraint sane_amount check (
        (effect = 'percent' and amount between 1 and 99) or
        (effect = 'days' and amount between 1 and 365)
    )
);

create table orders (
    id         uuid primary key,
    person_id  bigint      not null references people,
    plan_id    bigint      not null references plans,
    promo_id   bigint references promos,
    stars      integer     not null check (stars >= 1),
    days       integer,                            -- null: for life
    recurring  boolean     not null,
    state      text        not null check (state in ('open', 'paid')),
    -- A place under the limit of the promo code, kept while the person pays.
    promo_held_until timestamptz,
    created_at timestamptz not null,
    expires_at timestamptz not null,
    paid_at    timestamptz
);
create index orders_by_person on orders (person_id, created_at);
create index orders_by_promo on orders (promo_id) where promo_id is not null;

-- What happened to money and access. Rows are only ever added.
create table ledger (
    id          bigint generated always as identity primary key,
    kind        text        not null check (kind in ('payment', 'refund', 'trial', 'grant', 'revoke')),
    person_id   bigint      not null references people,
    plan_id     bigint      not null references plans,
    order_id    uuid references orders,
    charge_id   text,
    stars       integer     not null default 0,    -- signed: a refund is negative
    days        integer,
    forever     boolean     not null default false,
    paid_until  timestamptz,                       -- as Telegram reports it for a subscription
    cuts_through bigint,                           -- revoke: the newest entry it ends
    happened_at timestamptz not null,
    recorded_at timestamptz not null,
    source      text        not null check (source in ('update', 'star_book', 'bot', 'panel')),
    actor       text        not null,
    note        text        not null default '',
    constraint payment_shape check (kind <> 'payment' or (charge_id is not null and stars > 0)),
    constraint refund_shape  check (kind <> 'refund'  or (charge_id is not null and stars < 0)),
    constraint revoke_shape  check (kind <> 'revoke'  or cuts_through is not null),
    constraint credit_shape  check (kind not in ('payment', 'trial', 'grant') or (forever = (days is null)))
);
create unique index ledger_payment_once on ledger (charge_id) where kind = 'payment';
create unique index ledger_refund_once  on ledger (charge_id) where kind = 'refund';
create unique index ledger_trial_once   on ledger (person_id, plan_id) where kind = 'trial';
create index ledger_by_person on ledger (person_id, plan_id, id);
create index ledger_by_time   on ledger (happened_at);

create function refuse_change() returns trigger language plpgsql as $$
begin
    raise exception '% is append-only', tg_table_name using errcode = 'restrict_violation';
end $$;
create trigger ledger_is_append_only before update or delete on ledger
    for each row execute function refuse_change();
create trigger ledger_is_not_truncated before truncate on ledger
    for each statement execute function refuse_change();

-- Worked out from the ledger, never edited by hand. It exists for timers and lists.
create table access (
    person_id  bigint      not null references people,
    plan_id    bigint      not null references plans,
    until      timestamptz,                        -- null together with forever = false: none
    forever    boolean     not null,
    leave_at   timestamptz,                        -- until plus the grace days
    basis      text check (basis in ('payment', 'trial', 'grant')),
    updated_at timestamptz not null,
    primary key (person_id, plan_id)
);
create index access_by_plan on access (plan_id, leave_at);

create table subscriptions (
    order_id        uuid primary key references orders,
    person_id       bigint      not null references people,
    plan_id         bigint      not null references plans,
    first_charge_id text        not null,          -- Telegram names the subscription by it
    state           text        not null check (state in ('active', 'canceled', 'failed', 'stopped')),
    updated_at      timestamptz not null
);
create index subscriptions_by_person on subscriptions (person_id, plan_id);

create table refunds (
    charge_id    text primary key,
    person_id    bigint      not null references people,
    plan_id      bigint      not null references plans,
    stars        integer     not null,
    state        text        not null check (state in ('asked', 'done', 'failed')),
    requested_by text        not null,
    reason       text        not null,
    error        text,
    created_at   timestamptz not null,
    settled_at   timestamptz
);
create index refunds_open on refunds (person_id, plan_id) where state = 'asked';

create table memberships (
    person_id   bigint      not null references people,
    chat_id     bigint      not null references chats,
    presence    text        not null default 'unknown'
                check (presence in ('unknown', 'in', 'out', 'admin', 'banned')),
    presence_at timestamptz not null,
    -- True only for people this bot let in. Nobody else is ever removed.
    managed     boolean     not null default false,
    -- chats.link_no at the time the bot let them in. After a new linking the bot asks first.
    let_in_link integer,
    link        text,
    link_expires_at timestamptz,
    primary key (person_id, chat_id)
);
create index memberships_by_chat on memberships (chat_id, presence);
create unique index memberships_by_link on memberships (link) where link is not null;

create table batches (
    id         bigint generated always as identity primary key,
    chat_id    bigint      not null references chats,
    reason     text        not null default 'crowd' check (reason in ('crowd', 'relinked')),
    state      text        not null check (state in ('open', 'approved', 'dismissed')),
    created_at timestamptz not null,
    decided_at timestamptz,
    decided_by text
);
create unique index one_open_batch on batches (chat_id) where state = 'open';

create table removals (
    id         bigint generated always as identity primary key,
    person_id  bigint      not null references people,
    chat_id    bigint      not null references chats,
    batch_id   bigint references batches,
    state      text        not null check (state in ('held', 'queued', 'done', 'dropped', 'dismissed')),
    reason     text        not null,
    note       text        not null default '',
    created_at timestamptz not null,
    closed_at  timestamptz,
    snooze_until timestamptz
);
create unique index one_live_removal on removals (person_id, chat_id) where state in ('held', 'queued');
create index removals_by_chat on removals (chat_id, state, closed_at);

create table timers (
    id        bigint generated always as identity primary key,
    person_id bigint      not null references people,
    plan_id   bigint      not null references plans,
    kind      text        not null check (kind in ('soon', 'last_call', 'ended', 'leave')),
    due_at    timestamptz not null,
    until     timestamptz not null,
    state     text        not null default 'waiting' check (state in ('waiting', 'done', 'dropped')),
    done_at   timestamptz
);
create index timers_due on timers (due_at) where state = 'waiting';
create index timers_by_access on timers (person_id, plan_id) where state = 'waiting';

-- Every Telegram update is stored before it is confirmed to Telegram.
create table inbox (
    seq         bigint generated always as identity primary key,
    update_id   bigint unique,                     -- cleared when old: ids may start over
    kind        text        not null,
    body        jsonb       not null,
    state       text        not null default 'new' check (state in ('new', 'done', 'failed')),
    attempts    integer     not null default 0,
    next_try_at timestamptz not null,
    error       text,
    received_at timestamptz not null,
    done_at     timestamptz
);
create index inbox_new on inbox (seq) where state = 'new';

-- Every call to Telegram that changes something. Written together with its reason.
create table outbox (
    id         bigint generated always as identity primary key,
    kind       text        not null,
    lane       text        not null,               -- jobs of one lane run one by one, in order
    urgent     boolean     not null default false,
    person_id  bigint references people,
    chat_id    bigint references chats,
    link_no    integer,
    data       jsonb       not null default '{}',
    dedupe_key text unique,
    state      text        not null default 'waiting'
               check (state in ('waiting', 'running', 'done', 'failed', 'dropped')),
    attempts   integer     not null default 0,
    claim      uuid,
    run_at     timestamptz not null,
    lease_until timestamptz,
    deadline   timestamptz,
    error      text,
    created_at timestamptz not null,
    closed_at  timestamptz
);
create index outbox_live on outbox (lane, id) where state in ('waiting', 'running');
create index outbox_ready on outbox (urgent desc, id) where state in ('waiting', 'running');

-- Things only a human can settle.
create table attention (
    id          bigint generated always as identity primary key,
    key         text        not null,
    kind        text        not null,
    details     jsonb       not null default '{}',
    created_at  timestamptz not null,
    resolved_at timestamptz,
    resolved_by text
);
create unique index attention_open on attention (key) where resolved_at is null;

create table chat_checks (
    id          bigint generated always as identity primary key,
    chat_id     bigint      not null references chats,
    state       text        not null check (state in ('running', 'done', 'dropped')),
    started_at  timestamptz not null,
    finished_at timestamptz,
    headcount   integer,
    admins      integer,
    entitled_in integer,
    entitled_out integer,
    lapsed_in   integer,
    unnamed     integer
);
create unique index one_running_check on chat_checks (chat_id) where state = 'running';
create index chat_checks_latest on chat_checks (chat_id, id desc);

create table support (
    id          bigint generated always as identity primary key,
    person_id   bigint      not null references people,
    body        text        not null,
    answer      text,
    answered_by text,
    created_at  timestamptz not null,
    answered_at timestamptz
);

create table journal (
    id         bigint generated always as identity primary key,
    at         timestamptz not null,
    actor      text        not null,
    action     text        not null,
    person_id  bigint references people,
    chat_id    bigint references chats,
    plan_id    bigint references plans,
    details    jsonb       not null default '{}'
);
create index journal_by_person on journal (person_id, id);
create trigger journal_is_append_only before update or delete on journal
    for each row execute function refuse_change();
create trigger journal_is_not_truncated before truncate on journal
    for each statement execute function refuse_change();

create table accounts (
    id            bigint generated always as identity primary key,
    login         text        not null unique check (login ~ '^[a-z0-9._-]{2,40}$'),
    password_hash text        not null,
    role          text        not null check (role in ('owner', 'manager')),
    -- Grows when the password, the role or the state changes: older sessions stop working.
    auth_version  integer     not null default 1,
    disabled_at   timestamptz,
    locale        text        not null default 'en' check (locale in ('en', 'uk')),
    created_at    timestamptz not null
);

create table sessions (
    token_hash   bytea primary key,
    account_id   bigint      not null references accounts,
    auth_version integer     not null,
    csrf         text        not null,
    created_at   timestamptz not null,
    expires_at   timestamptz not null
);

create table login_attempts (
    id  bigint generated always as identity primary key,
    key text        not null,
    at  timestamptz not null
);
create index login_attempts_by_key on login_attempts (key, at);

-- A form of the panel works once. Sending it again, by a double click say, changes nothing.
create table used_forms (
    id uuid primary key,
    at timestamptz not null
);

create table facts (
    key   text primary key,
    value jsonb not null
);
