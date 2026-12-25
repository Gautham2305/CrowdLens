# Data and privacy

What CrowdLens stores, where it goes and when it ends. The published privacy policy (`/legal/privacy`) says the same in
fewer words. A lawyer has not reviewed either text. That review is required before the first customer.

## Classes

The class decides the treatment. The name of the environment does not.

| Class | Examples | Rule |
|---|---|---|
| Secret | Passwords of test accounts, webhook secrets, signing keys, provider keys | Encrypted with a key per workspace, or a file that only one container can read. Never in a log, a prompt, evidence or a report |
| Customer content | Page text, addresses, network metadata, findings, small pictures of elements | Redacted before storage, separated per workspace, signed, deleted on schedule |
| Account | Name, email address, Google and Whop identifiers | Readable by its workspace and by the sign-in and billing roles |
| Financial | Credit ledger, subscriptions, payment events, disputes | Never changed, kept for the legal period, without a name after a workspace closes |
| Operational | Counters, timings, error types | No customer content. Workspace numbers may appear in logs |

Treat every environment that holds real customer data as production. Raw recordings of pages are refused in the production
settings, and no setting turns them on there.

## What is stored, and for how long

| Data | Place | Ends |
|---|---|---|
| Findings, steps, page text of a run | PostgreSQL and the evidence store | After the time that the workspace owner chose, 7 to 365 days, 90 by default |
| Pictures of elements with a confirmed defect | Evidence store | Same. Off until the owner of a workspace turns them on |
| Test accounts | PostgreSQL, encrypted | When the owner removes them or closes the workspace |
| Run totals (counts, credits, dates) | PostgreSQL | When the workspace closes |
| Ledger, payments, disputes | PostgreSQL | 2555 days after closure (`FINANCIAL_RETENTION_DAYS`). An accountant must confirm this period |
| Audit log | PostgreSQL | Same period as the ledger |
| Backups | Encrypted, `pgBackRest` | Four weekly full backups. Erased data is gone from all of them after about five weeks |

Whole-page pictures, video, traces and network archives are not stored.

## Who receives data

| Receiver | Receives | Purpose | Off switch |
|---|---|---|---|
| Anthropic | Redacted page text, addresses, names of controls, goals. If `INFERENCE_LAYOUT_MAPS` is on, a drawing of boxes and grey tones without text or pictures | The models behind the simulated people | Workspace setting "model processing". Runs are then refused |
| Google | Sign-in. If `GOOGLE_CRUX_API_KEY` is set, the origin of a tested site | Accounts, field speed data | Leave the key empty |
| Whop | Email address or Whop identity at checkout, plan, amounts | Payment | None. It is the payment provider |
| The hosting provider and the S3 provider | All stored data. The bucket must encrypt by default, or set `S3_KMS_KEY_ID` | Operation | None |
| The alert receiver | Name of the alert and counters | Operation | None |
| The customer's own webhooks | Run number, status, counts | Customer's choice | Customer removes the webhook |

Sign a data processing agreement with each before selling to business customers, and list them publicly.

## How contact data is kept out

1. Values of form fields, email addresses, card numbers, phone numbers and tokens are replaced before a prompt, evidence or
   a log line is written.
2. A name or a value that a form on the site has shown is replaced everywhere in that run.
3. In a picture, text boxes and text that looks personal are covered before the picture is encoded.
4. Address parameters that can carry a token are removed.

**Limits.** A name in ordinary page text is replaced only if a form on a visited page revealed it. Text inside an image is
not recognised. This is why customers are told to use test data, and why pictures are off by default.

## Rights of a person

- **Access:** the owner exports each run as JSON, CSV, HTML or PDF. Account data is shown in the settings.
- **Erasure:** the owner closes the workspace. Runs stop, the subscription is cancelled at Whop, evidence is deleted before
  the rows that name it, the account is erased, and the ledger stays without a name.
- **Objection to model processing:** the workspace setting.
