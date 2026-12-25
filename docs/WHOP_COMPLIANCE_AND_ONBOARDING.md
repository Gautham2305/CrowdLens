# Whop: payments, plans and store rules

Whop is the only payment provider. It takes the card, sends the receipt and keeps the subscription. CrowdLens turns a payment
into credits after it has read the payment back from Whop.

Fees, payout times, tax handling and store rules change. Read them on whop.com and in your Whop dashboard. This file repeats
none of them, because an earlier version stated numbers that nobody had checked.

## What you must settle yourself

- Verify your identity or company at Whop, and connect a payout account.
- Ask your accountant about income tax, GST or VAT, and export papers for your country, and how long you must keep payment records.
- Read Whop's rules for prohibited products. Describe CrowdLens as a testing tool for sites that the customer owns. It checks
  ownership of a domain, stops at real payments, and needs a signed permission for load tests. It is not a tool for attacks.

## Set it up

Do this in the sandbox first, then again in production with new keys. Nothing from the sandbox works in production.

1. Make one product with these plans, in US dollars:

   | Key | Type | Price | Credits |
   |---|---|---|---|
   | `builder` | monthly | 49 | 120 |
   | `pro_team` | monthly | 149 | 400 |
   | `agency_scale` | monthly | 349 | 1000 |
   | `credit_pack_100` | one time | 29 | 100 |
   | `credit_pack_500` | one time | 119 | 500 |

2. Put the plan numbers in `WHOP_PLAN_MAP_JSON`. Price, credits and period there must equal the plan, or a payment waits for an operator.
3. Make an API key and set `WHOP_API_KEY` and `WHOP_COMPANY_ID`.
4. Add a webhook to `https://YOUR_DOMAIN/api/webhooks/whop` for payments, refunds, disputes and memberships. Set `WHOP_WEBHOOK_SECRET`.
5. To let customers link their Whop account, set `WHOP_CLIENT_ID` and `WHOP_CLIENT_SECRET`.
6. To let customers enter from inside Whop, make an app whose page is `https://YOUR_DOMAIN/whop`. Set `WHOP_APP_ID` and
   `WHOP_TOKEN_PUBLIC_KEY`. Take the key from Whop's own app kit, not from a web page.
7. Set `WHOP_ENV`. Production refuses `sandbox` unless `ALLOW_SANDBOX_BILLING=true`.

## Test in the sandbox

After each line, compare the credits page, the operator console and Whop. All of this is tested offline with imitated messages. No line has been tested with Whop itself.

| # | Do this | Expect |
|---|---|---|
| 1 | Buy each of the five plans | Credits arrive once. The page after checkout says so |
| 2 | Send the same webhook again from Whop's dashboard | Nothing changes |
| 3 | Stop the API, buy a pack, start the API and wait for maintenance | The credits arrive without the webhook |
| 4 | Buy with a 20% coupon, then with 80% | The first is granted with a notice to the operator, the second waits for a decision |
| 5 | Refund a pack in full, then half of another | The unused credits go. If they were spent, the balance goes below zero and new runs stop |
| 6 | Let a renewal succeed | New credits, once |
| 7 | Let a renewal fail | The plan works for 5 more days, then new runs stop |
| 8 | Change the plan up and down | The limits follow the new plan |
| 9 | Cancel in CrowdLens, and another in Whop | It stays active until the paid period ends, and both sides show it |
| 10 | Open a dispute, win one and lose one | Credits are frozen, then released or removed |
| 11 | Open the app inside Whop, link the account | The page opens in the frame. A changed token is refused |
| 12 | Close a workspace with an active plan | Whop shows the subscription as cancelled |

## Switch to production

1. Lines 1 to 12 passed. The legal pages are public: `/legal/terms`, `/legal/privacy`, `/legal/refunds`, `/legal/aup`.
2. Whop has verified you.
3. Use the production keys, plan numbers and webhook secret, `WHOP_ENV=production`, `ALLOW_SANDBOX_BILLING=false`. Run `prepare_secrets.py` again and restart.
4. Buy the smallest pack with your own card and refund it. Both must arrive in the ledger.
