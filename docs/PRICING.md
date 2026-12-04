# Pricing policy (fireside)

This is the business rule the accounting epics (#28, #39, #43, #44) are built
against. It settles one question the spec left implicit: where the margin lives.

## The rule

Two lines, each covers its own cost. Nothing sells below cost.

1. **Character capacity** (the designated sale connection) sells at
   **provider rate + our fee**. The fee covers the per-transaction payment
   fee (Stripe, ~3-6%) plus a small spread for infrastructure and support.
2. **The platform tier** (recurring) pays for the server, storage, and updates,
   and stays cheap. It is *not* a per-character charge and buys nothing but the
   platform — that is stated explicitly at purchase.

**BYO-key self-host stays the zero-margin floor.** A user who runs the open
source server with their own provider key pays nothing to us and is not
subsidised by anyone.

## Why not sell characters at raw provider cost

Selling at cost loses money on every sale at any volume:

- the payment fee is per-transaction, so it is a fixed toll on each purchase;
- provider cost scales with use, so a cost-exact price can never be ahead;
- if the platform tier were made to carry the whole margin instead, it would be
  priced for the heaviest user — exactly the one who costs the most.

The earlier draft of #43/#44 had the sale rate set equal to the provider rate
("no markup or fee adjustment"). That number was set to zero by omission, not by
policy. Chris's call on 2026-10-16: put the policy here, keep the arithmetic.

## How this fits the spec without changing it

The spec is right that the host stays dumb and the plugin is the sole authority
on price (#33, #43, #44). So the fee is **not** applied by the host. It lives
inside the rate the designated sale connection's plugin reports:

- the **sale connection** is a Fireside-authored plugin wrapping the chosen
  provider; it reports a rate that already includes our fee;
- every other connection is pass-through and reports the raw provider rate;
- `characters = floor(payment / reported_rate * 1_000_000)` from #43 is then
  correct exactly as written — no host-side markup, no host-side fee math.

The user sees the rate and the number of characters it buys. The provider's
public price is a lower bound they can compare against; the difference is the
fee, which we do not hide behind a fake "credit" abstraction.

## What stays out of scope

- Currency conversion. Rate and sale currency must match (#44).
- Retrofitting fee onto already-purchased characters. Purchased quantities are
  fixed; later price changes affect future purchases only (#45).
- Local/open-source engines. If a self-hosted TTS engine is wired in as a
  provider, its rate is 0 and it can be the sale connection at 0 + fee; that is
  the real supply lever against Azure's commitment-tier wall.

## Mechanics: the character ledger (2026-10-20)

The unit of the credit ledger is the character, and the plugin is the authority
on it, so the host stays dumb:

- The sale connection's plugin reports `sale_rate_per_1m` = (provider rate +
  per-1M-chars infra fee) * markup. Both the infra fee and the markup are fields
  on the plugin's own config screen; the host never computes a price.
- A payment of `payment` USD buys `characters = floor(payment / rate * 1_000_000)`
  and the balance becomes characters. The rounding is floored, so the fraction
  the money cannot fund lands on us, not the buyer.
- A metered run holds its estimated characters before it starts (the host holds
  `Quote.price` in `Quote.currency`), the plugin reports the real count after,
  and a run the balance cannot cover is refused up front. An `unknown` report
  stays held and visibly pending, never guessed.

Payments sit behind `host/payments.py`: no provider ships, so the purchase route
refuses ("purchases are held until a payment provider lands") until an operator
registers one. `GET /credits` is read-only (balance, rate, bundles);
`POST /credits/purchase` is the only route that turns a payment into characters.

Still to build: the payment provider once it is registered (the tier and storage
screens ship first, priced from the provider when one exists).

## A settled checkout lands twice (2026-10-21)

A buyer who pays and then closes the tab must still get their plan, so there are
two ways the same sale is recorded, and both are safe:

- `POST /billing/confirm` is the browser's fast path. It needs a session and the
  Checkout Session id, and it re-reads the session from the provider.
- `POST /webhook/<provider>` is the provider's own server-to-server call. It is
  public by necessity, so the *signature* is the whole authentication: the body
  is not read until the provider verifies it. A forged or replayed body changes
  nothing.

The two write the same rows (both writers are upserts), so it does not matter
which arrives first, and the provider's retries are harmless. A render is only
metered against the sale connection, never a BYO-key connection, and a fresh
render pays only for characters it actually synthesises.

To turn Stripe on: set `FIRESIDE_PAYMENT_PROVIDER=payments_stripe`,
`FIRESIDE_STRIPE_KEY=sk_...` (test or live), and `FIRESIDE_STRIPE_WEBHOOK_SECRET=whsec_...`
for the endpoint registered at `/webhook/stripe` in the Stripe dashboard. With
no key, or no webhook secret, purchases refuse and the webhook refuses; the
honest default is off.

Stripe's ladder is not written in the provider: `payments_stripe.default_plans()`
reads `LIST_PRICE_CENTS` above and emits both cycles of every rung, month first,
plus the storage block. A provider with its own price table is a second
authority, and the one time the two disagreed a reader was shown $5 and asked
for $3 (2026-11-13). `tests/test_stripe_catalog.py` compares the provider's table
against `LIST_PRICE_CENTS` and proves the comparison can fail.

## The plan model (2026-10-21)

Three paid rungs and one add-on, named in `host/quota.py` and priced by the
provider from `LIST_PRICE_CENTS`:

| plan | included | monthly | a year |
|------|----------|---------|--------|
| free | 500 MB | none; the sign-up default | - |
| Reader (`platform`) | 2 GB | $5 | $36 |
| Listener | 5 GB | $10 | $96 |
| Studio | 10 GB | $22 | $240 |
| storage | +5 GB per block | provider's price per block | - |

An account on **free** is put there when its user row is first created
(`auth._start_on_free_tier`). An account with **no plan row at all** (created
before the free tier existed) fails open to the platform allowance rather than
being cut to 500 MB - a plan name we do not recognise must never lock a user out
of their own library.

**Storage blocks are an add-on, not a tier.** They live in their own table and
add bytes on top of whatever tier you are on; buying blocks never moves you off
platform/free. `GET /plans` returns the tiers and the block for the screen;
`GET /storage` reports `storage_blocks` and the summed `allowance_bytes`.

**Free buys no blocks (Chris, 2026-11-09).** The room on the shelf is the whole
reason to buy the platform, so it is not for sale as a block on free. A free
account may put dollars in the wallet and spend them on narration; storage
starts with the Reader plan, and blocks are then a mid-cycle top-up on a paid
plan. `POST /billing/checkout` refuses a blocks-only order from a free account
(`402`); a cart that also names a paid tier is allowed, because that buyer is
upgrading in the same purchase. The screen hides the block button on free and
shows the way to the plans instead.

**A comp is a plan row with `provider='admin'`.** An admin sets an account's tier
from the plans screen (`POST /admin/plan`); nothing downstream can tell a comped
row from a paid one except that field.

### Does the monthly cover the cost of hosting a user?

The marginal cost of one user is small; the fixed cost of the box is not, so the
tier must be read against how many people are on it.

- Blob storage: ~$0.018/GB/mo (hot LRS, US). 2 GB stored is ~4c/mo.
- Egress: $0.087/GB after the first 100 GB/mo. A heavy listener (a few hours a
day) is maybe 20-30c/mo.
- Per-user marginal, all in: **roughly $0.15-0.35/mo.**
- Fixed: one always-on Container App replica + a small MySQL Flexible Server is
  on the order of **$55-60/mo** together, shared across everyone.

So at the $3/mo platform tier a user's own cost is covered with room to spare,
but the fixed cost is carried by the crowd: **~20 subs break even on the box,
~50 leave a real margin.** A 5 GB storage block costs us ~9c/mo and sells for
$2/mo. The block was $1 until 2026-10-22: at that price Stripe's 30c flat fee ate
a third of it, so the block is priced to clear its own fees, not to make a margin. These fixed figures are list-price estimates from the Azure calculator,
not a measured bill; the honest next step is to check them against the live
invoice once there are users. The egress figure is the one to watch, since
streaming scales with listening, not with storage.

## Storage: a held book bills its own bytes

Chris's rule (2026-10-20), and the launch model: **drop a book, and it consumes
storage.** Every distinct blob a user's shelf names - chapter text, the audio,
its renditions, its cover - counts against that user's plan, once per blob.

- **No sharing discount.** Two people holding the same book each bill its bytes.
  Content addressing still keeps one physical copy on disk; billing is per shelf,
  never per copy. This was a deliberate simplification: the refcount/auto-release
  model was more code and more ways to be wrong, and it charged nobody for the
  common case.
- **The allowance is the account's plan plus any storage blocks** (free 500 MB,
  platform 2 GB, +5 GB per block). An account with no plan row fails open to the
  platform tier, so it is never locked out of its own library.
- **A write that would cross the allowance is refused up front** (import, cover,
  render). Existing bytes are never silently removed to make room.
- **Promote-to-shared is parked.** Handing a book to the shared catalog so it
  stops billing you is a real later feature; nothing here releases storage
  automatically.

Cost lever: because storage is a pluggable backend, Azure Blob lifecycle rules
move rarely-read books down through hot -> cool -> cold -> archive. Blob storage
at the hot tier is ~$0.018/GB/mo (LRS, US), cool ~$0.01, archive ~$0.002, so the
bytes are rounding error next to the server; the tier's real cost is the box.

## The tier includes characters now (2026-11-06)

Chris's call: a tier that buys nothing to listen to reads as a paywall on an
empty room, so **the platform tier carries `quota.PLATFORM_MONTH_CHARS` =
50,000 characters per paid period**, spent exactly like bought credit. The unit
is characters, not money, so a BYO-key account spends its allowance at raw
provider cost and a normal account spends it at the sale rate; nothing has to be
converted or re-derived.

- It is granted lazily, on the reads that care (`GET /credits`, and just before a
  render reserves): `host/allowance.py:due`.
- It is idempotent by construction. The ledger row's id is
  `allowance:<user>:<current_period_end>`, so a reload, a retry or two tabs at
  once cannot stack a second 50k: the primary key refuses it.
- It is granted only while `billing.active` is true, which checks the paid period
  against the lapse grace window, not just the status word. A lapsed row carries
  no allowance and unused characters do not roll forward to the next period.

At 50k characters a month, the giveaway costs us about $0.98 of Azure speech
(Azure neural, per-character) and substitutes for about 45 minutes of audio a
listener would otherwise have bought. On the **$3/mo** tier ($2.61 net after the
30c and 2.9% fees) that still leaves roughly $1.60 before per-user egress.

The price is Chris's call as of 2026-11-06: **$3/mo, $36/yr**, on the reasoning
that $6 for a platform that still makes you buy credits is the part that reads as
greedy. My own note at the time: $3 survives 50 subscribers (~$84/mo net) and it
caps the slope at about half of what $6 would earn at the same headcount, so the
tier's job is retention and the character line keeps the margin.

### Revised 2026-11-09: monthly is dearer than a year

Chris's call: **$5/$10/$22 a month, $36/$96/$240 a year** (which is $3/$8/$20 a
month when the year is paid up front). The yearly price is unchanged and is now
the only place a reader sees the old monthly figure; that is the point of it.

Paddle cannot edit a price's amount, so this is three new monthly prices
(500/1000/2200 cents) and three archived ones. A subscriber left on the old
monthly price keeps paying $3 until their plan changes, which is the honest
default: no silent increase mid-period.

## What $5 buys, said out loud (2026-11-09)

Dollar credits removed the one number a buyer could reason with. The wallet now
shows it, computed from the same sale rate the checkout pins
(`sale_rate_per_1m_chars`), so the shelf and the receipt cannot disagree.

At the current retail rate (**$18.75/M characters** = Azure neural $15 x1.25) and **~54,000 characters per listening hour** (~150 wpm at ~6
characters a word):

| Add | Characters | Listening at normal speed |
|---|---|---|
| $5 | ~254,000 | ~4 hr 45 min |
| $10 | ~509,000 | ~9 hr 25 min |
| $25 | ~1,273,000 | ~23 hr 35 min |
| $50 | ~2,547,000 | ~47 hr 10 min |

The copy says "as of today" and "about" on purpose. It is a rate against the
provider's current price, not a promise about next year's: if Azure's price
moves, the table moves with it, and nobody was told otherwise.

Two lines that must be on the panel, not in a policy page:

- **Credit does not expire.** It stays in the wallet until spent, and nothing is
  taken back for being unused.
- **Refunds:** money added to the wallet is not refundable, except where the law
  requires it or where we charged twice for the same thing.

Minimum top-up is **$5**: Paddle's $0.50 fixed fee is 10% at $5 and 21.7% at $3.

## Self-serve billing (settings > Plan & billing)

A subscriber has one screen for what they pay and how to stop it. It shows the
plan name, the next charge date, storage used against the allowance, and two
controls: **Change card or billing details** (opens the provider's portal, so no
card detail passes through this server) and **Cancel renewal**.

Cancelling is scheduled, not immediate: Paddle keeps the subscription `active`
and records a `scheduled_change` until the paid period ends. Status therefore
cannot tell "renews on the 7th" from "stops on the 7th", which is why
`subscriptions.cancel_at` exists and is written by `billing.project()` from
`scheduled_change_at`. The screen says "Stops on ..." from that date, and hides
the cancel button once it is set.

Moving rung does not open a second subscription: `PATCH /subscriptions/{id}`
with the complete item list and `proration_billing_mode:
prorated_immediately` (Chris picked that mode, 11-09). The cycle stays what the
subscriber bought, read back from the price id on the subscription because our
own row does not store it. A change is refused while a cancel is scheduled:
prorating onto a period that is about to end would charge for time they will not
have.

Resuming a scheduled cancel is `PATCH /subscriptions/{id}` with
`scheduled_change: null`, which Paddle's update-subscription doc states is the
only way to set that field and removes the change. Verified against the doc
(fetched 11-10), not yet against a live sandbox subscription: no fake subscription
in the sandbox has a pending cancel to clear. That is the one step here with an
open receipt.
