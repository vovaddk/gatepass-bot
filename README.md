# Gatepass

[![CI](https://github.com/vovaddk/gatepass-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/vovaddk/gatepass-bot/actions/workflows/ci.yml)

A Telegram bot that sells access to private channels and groups, and then keeps watch: whoever has
paid can get in, whoever has not cannot stay.

[Ukrainian summary below](#українською) · MIT licence · Python 3.12+, aiogram 3, PostgreSQL

![The overview: matters that wait for the owner, people with access, Stars by month](docs/overview.png)

> **This has never run against the real Telegram.** I have no token for it, and I did not want to
> pretend. Everything was checked against a stand-in that I wrote from the public documentation. It
> loses answers, repeats updates and says 429 on purpose. [What I read and what I had to
> guess](docs/assumptions.md) is written down, and there is a [short check](#try-it-with-your-own-token)
> you can do with your own token.
>
> This is an unofficial project. It is not connected with Telegram. All people, channels and payments
> in the pictures are invented.

## What it does

**For a member.** Choose a plan, agree to the terms, pay with Stars, press one button, and you are in.
The bot reminds you before the end, keeps your place for a few grace days and lets you come back
with one payment. Everything is in English and Ukrainian.

**For the owner.** A small web panel: who has access and until when, what came in, who stays, who is
about to leave and why people left. Access can be given or ended by hand, with a reason that stays
in the journal.

- Plans for a month, a year, any number of days or for good, with free days and promo codes. One
  plan can open several chats.
- A plan can renew by itself every 30 days. Telegram allows no other period.
- Every payment, refund and gift is one line in a book that the database refuses to change. Access is
  always worked out from that book.
- Refunds from the panel. Access closes when the money is really back.

![People with their days drawn as wristbands](docs/people.png)

Each band is one person's days in one plan. The dark line is today.

<img src="docs/phone.png" width="300" alt="The overview on a phone in the dark theme">

## The hard part

Selling is easy. The trouble is in what happens at the same moment.

| Moment | What must not happen | What happens here |
| --- | --- | --- |
| A payment arrives while the bot is removing that person | They have paid and are outside | The bot looks again right before the call. If the call is already on its way, it sends a new invitation at once |
| Somebody pays the link of a subscription that has ended | They get the old price, and a refund stops the wrong subscription | An ended subscription needs a new order. If one link is paid on two devices, the older subscription is stopped |
| A refund arrives while they are joining | They are inside for free | The approval is checked again after Telegram's answer |
| Telegram repeats a payment, or tells about it a day late | 60 days for one payment | The charge id can be in the book once |
| Telegram's answer gets lost | The bot removes twice, or refunds twice | Before it repeats a removal, the bot asks where the person is now. A second refund of the same payment is refused by Telegram |
| The bot was down for two days | Payments are lost with the old updates | It reads Telegram's list of transactions before it removes anybody |
| The owner unticks a chat in a plan by mistake | 300 people are thrown out | Above a daily limit nobody is removed at all, and the owner is asked |
| The chat is unlinked and linked again while a call is on its way | An old answer changes the new link | Every link has a number, and answers for an old number are dropped |
| An owner loses the role or the password while signing in | The old rights still work | The account is checked once more, locked, in the transaction that writes |

Each row has a test. Where it is about a moment, the test stops the program at exactly that point and
does not wait for luck.

### How it is built

```
Telegram ──updates──▶ inbox ──▶ handlers ──▶ ledger ──▶ access ──▶ settle()
    ▲                                                                 │
    └──────────── worker ◀── outbox (jobs with a lease) ◀─────────────┘
                                   ▲
        timers in the database ────┘        panel: the same functions, the same locks
```

- **An update is saved before it is handled.** Only then does Telegram get the confirmation.
- **The ledger only grows.** Triggers refuse `update`, `delete` and `truncate`. Access is a sum over its lines, so
  a late or repeated message gives the same result in any order.
- **One function decides.** `settle()` compares what a person has the right to with where they are,
  and writes down the difference as jobs. Payments, refunds, timers, the panel and the regular
  check all end there.
- **No transaction stays open during a call to Telegram.** A job takes a lease, calls, and then
  writes the result only if the lease is still its own.
- **The panel has no JavaScript**, and its security policy allows none. The menu, the confirmations
  and the charts are HTML, CSS and SVG.

## What a bot cannot know

- **Telegram gives bots no list of members.** The bot sees the total, the administrators, and
  people it has met. It can say "there are nine people inside whom I do not know", but not who they
  are. The panel shows exactly that.
- So it **removes only people it let in itself**. People added by hand and administrators are never
  touched. Whoever was inside before the bot came stays inside.
- Bans made by an administrator are respected. If a banned person pays, the owner is told.
- An invitation is useless to anybody else: it only lets you ask to join, and the bot approves by
  name. A person who is inside can still copy and share what they read. No bot can prevent that.

## Why only Stars

Telegram requires digital goods in bots to be paid with Stars. Cards, bank transfers and
cryptocurrency for access to a channel break those rules, and the bot can be blocked for it. This is
why there is no other payment method and no "pay the admin directly" button.

Telegram also has its own paid invitations (`createChatSubscriptionInviteLink`). If you have one
channel and one monthly price, they are simpler than this bot. They cannot do years, free days,
promo codes, groups, or one payment for several chats.

## Look at it in five minutes

You need [uv](https://docs.astral.sh/uv/) and a PostgreSQL server with an **empty** database.

```sh
uv sync
export GATEPASS_DATABASE_URL=postgresql://user:password@127.0.0.1:5432/gatepass_demo
uv run gatepass demo
```

It starts the stand-in for Telegram, the bot and the panel, fills the database with eight months of an
invented cooking channel, and prints two logins.

## Try it with your own token

Use a test channel with nobody in it who matters. Stars that you pay to your own bot can be refunded
from the panel.

1. Create a bot with [@BotFather](https://t.me/BotFather). Copy `.env.example` to `.env`, fill in the
   token, your own Telegram id and the database.
2. ```sh
   uv run gatepass account add olena
   uv run gatepass bot      # in one terminal
   uv run gatepass panel    # in another
   ```
   For a look on your own computer, set `GATEPASS_PANEL_SECURE_COOKIE=false`.
3. Send `/start` to the bot. Add it to a private channel as an administrator who may invite and ban
   users. The chat appears in the panel.
4. Write the terms, create a plan for 1 Star and buy it from a second account.
5. Look at these first, because the documentation does not settle them: does the request to join get
   approved; does the panel say "let in by the bot"; does a refund close the door; does a renewal come
   after 30 days.

For real use, put the panel behind a proxy with HTTPS and run `bot` and `panel` as two services. One
bot process per database: a second one refuses to start. Behind a proxy, set
`GATEPASS_PANEL_TRUSTED_PROXY` to its address, or all visitors share one limit of wrong passwords.

## What was checked

- 351 tests without a browser: the arithmetic of access with random histories (Hypothesis), and
  the whole bot against the stand-in and a real PostgreSQL server.
- Each call to Telegram on the way from the first message to the removal, and the refund: with a lost
  request, a lost answer, 429 and an error 500.
- The panel in Chromium, Firefox and WebKit: every page in two languages, two themes and two widths,
  with [axe](https://github.com/dequelabs/axe-core) for accessibility, and moving around with the
  keyboard. WebKit does not stop at links with Tab by default, so there the test puts the focus on them.
- The tests themselves: 26 important lines were broken on purpose, one at a time, and every time a
  test noticed.
- A second pair of eyes: an independent review found 16 mistakes, and then five more in the
  corrections. An automated security review then found four: three about paying one
  subscription link twice and one about addresses behind a proxy. All are corrected, and the ones in the code have tests in
  `tests/db/test_second_look.py` or beside it.

Run it yourself:

```sh
uv run ruff check && uv run ruff format --check && uv run mypy
export GATEPASS_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
uv run pytest tests/unit tests/db
uv run playwright install chromium && uv run pytest tests/browser
```

The role in that address must be a superuser: the tests create their own databases and delete them.
Without the address the tests fail. They are not skipped.

**Not checked:** the real Telegram, real Stars, a real month of waiting, screen readers with a person
listening, and phones in the hand.

## Known limits

- A month is 30 days and a year is 365, as in Telegram's own subscriptions.
- A message may arrive twice if Telegram's answer to it gets lost. Money and access cannot be doubled.
- Somebody who pays in the very second of removal may have to press the invitation once more.
- If a member leaves and is added by hand while the bot is off for more than a day, Telegram forgets
  both events. The bot then still counts that person as let in by itself.
- Basic groups are not supported, only supergroups and channels.
- To link a chat again after unlinking it, the bot has to be taken out and added once more. It then
  asks before it removes anybody it had let in earlier: they may have been added by hand meanwhile.
- The retention table is counted from the book each time the overview opens. With 10,000 people that
  took about 0.6 seconds here.
- Stars can be withdrawn only after a delay and by Telegram's rules. The panel shows what people paid,
  not what you will receive.

## Українською

Gatepass продає доступ до закритих каналів і груп у Telegram за зірки та сам стежить, хто має право там
бути. Є плани на місяць, рік або назавжди, безплатні дні, промокоди, нагадування, пільгові дні та
повернення грошей. Книгу оплат не можна змінити, а доступ завжди обчислюється з неї. Якщо бот мав би
видалити забагато людей одразу, він зупиняється й питає власника. Бот і панель власника працюють
українською та англійською.

Зі справжнім Telegram бот ще не працював: усе перевірено на замінникові, написаному за
документацією. Подивитися можна командою `gatepass demo`, вона не потребує токена.
