# SnapEat monetization v2 — release candidate

## Approved product policy
- Free: 5 weighted AI credits per UTC calendar month; at most one paid AI operation/day and two photo/label operations/month.
- Pro: 100 weighted AI credits per rolling 30-day subscription period; at most 10 AI credits/day.
- Pro price: 300 RUB per 30 days. New orders use the current catalogue price; existing YooKassa orders keep the immutable amount stored in `payment_orders`, which the webhook verifies.
- Costs: food text/coach/analytics/profile tuning/alternatives 1; voice/photo/label 2; daily meal plan 5; weekly meal plan 10; prep plan 2.
- Manual diary, catalogue/search, water, weight, basic stats, history, achievements, favourites and manual nutrition edits remain free.
- Purchased AI packs are non-expiring. Expiring period credits are consumed first; purchased credits cover any shortfall. Ticket-funded meal plans still count against daily provider-use limits.

## Spend safeguards
- Free target ceiling: $0.05/month.
- Pro target ceiling: $0.75/30 days.
- Global target ceiling: $83.33/month.
- These are conservative internal budget ceilings, not measured provider invoices.
- The admin panel uses one blended input/output token rate for all configured AI models. Configure it conservatively from the actual provider contract/invoice. If either rate is zero, paid AI calls fail closed. Never treat missing rates as free usage.

## Implementation status
- Weighted period ledger, credit reservation/settlement, purchased-credit top-up, per-user/global spend reservations and provider token attribution are implemented in the feature branch.
- Mini App shows weighted credit balance and separately purchased credits; admin panel exposes weighted usage/spend totals and provider-rate settings.
- Free meal-plan generation stays local and is limited to one generation per ISO week in Europe/Moscow; PRO/ticket AI plans are metered.
- YooKassa checkout persists each order amount and verifies webhook amount against that immutable order amount, so a new 300 RUB catalogue price does not rewrite pending 299 RUB orders.
- SQL migration is included and has been applied to isolated Neon test branch `snap-eat-monetization-v2-test`. Production branch has not been migrated.
- GitHub Actions compile, JavaScript syntax, import smoke test and unit-test checks passed on the current feature branch as of the last completed run.

## Release gate
Do not merge or deploy until a human has verified the real provider token rates and saved them in the admin panel, reviewed the diff, and approved the production database migration/deploy. Production database and Render have not been changed by this work.


## Follow-up hardening
- The Free local meal-plan entitlement is now keyed by ISO week in Europe/Moscow. Existing lifetime counters remain compatible: the first request in a new week resets the effective usage without deleting historical data. Failed generation refunds only the same week's quota.
