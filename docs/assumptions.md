# What was read, and what was guessed

The bot was never connected to the real Telegram. Everything here was checked against a stand-in
([`src/gatepass/standin/telegram.py`](../src/gatepass/standin/telegram.py)) that was written from
the public documentation, version 10.5 of the Bot API, read in December 2026.

## Taken from the documentation

| Rule | Where it is written | What the bot does with it |
| --- | --- | --- |
| Digital goods and services are sold for Telegram Stars only | [Payments for digital goods](https://core.telegram.org/bots/payments-stars), [Terms of Service for bot developers, 6.2](https://telegram.org/tos/bot-developers) | There is no other way to pay |
| A subscription lasts exactly 2,592,000 seconds and costs at most 10,000 Stars | [createInvoiceLink](https://core.telegram.org/bots/api#createinvoicelink) | Only a 30-day plan can renew by itself |
| A pre-checkout question has to be answered within 10 seconds | [PreCheckoutQuery](https://core.telegram.org/bots/api#answerprecheckoutquery) | It is answered before anything slow happens |
| The bot has to answer `/paysupport` | [Payments for digital goods](https://core.telegram.org/bots/payments-stars) | Questions go to the panel and to the owner |
| A link that asks for approval cannot have a limit of members | [createChatInviteLink](https://core.telegram.org/bots/api#createchatinvitelink) | The bot approves by name, not by link |
| `unbanChatMember` without `only_if_banned` removes a member, who may come back | [unbanChatMember](https://core.telegram.org/bots/api#unbanchatmember) | People are removed, never banned |
| There is no method that lists the members | [Available methods](https://core.telegram.org/bots/api#available-methods) | See the limits in the README |
| Updates are kept for 24 hours | [Getting updates](https://core.telegram.org/bots/api#getting-updates) | The list of Star transactions is read too, so a missed payment is found |
| About 30 messages a second in all, one a second to one chat, 20 a minute to a group | [Bots FAQ](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this) | The bot does not count its own messages. When Telegram says 429, all its workers keep quiet for as long as Telegram asks |

## Guessed

The documentation says nothing about these. The bot is written so that a wrong guess is safe, and
each guess is worth a look on the first day with a real token.

| Guess | If it is wrong |
| --- | --- |
| A renewal may arrive with or without a pre-checkout question | Both are handled |
| The error texts `HIDE_REQUESTER_MISSING`, `USER_ALREADY_PARTICIPANT`, `CHARGE_ALREADY_REFUNDED`, `member not found` | The job is given up and shown to the owner. The next check of the chat puts the member list right |
| When the bot approves a request, `chat_member` names the bot as the one who did it | The person counts as added by hand, so the bot would not remove them. The owner can hand them over in the panel |
| A refund that was started in Telegram itself comes as a message or appears in the list of transactions | Access stays open until the next reading of the list |
| Two payments for one order are possible, for example from two devices | Both are counted: each has its own charge id |
