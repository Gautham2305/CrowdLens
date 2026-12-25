# Audit of the whole system

25 December 2026. This review covers every part of the product, including the changes that were made during the review. The
reviewer also wrote those changes, so this is a self-review. Automated outside reviews of the pull request found six more
problems, which are marked. An outside penetration test and an outside accuracy test are
still needed.

The 131 earlier findings and 90 acceptance criteria are in [the matrix](acceptance-matrix.md). This file lists what the fresh
review found **beyond** them. Every item is fixed and has a test, unless it stands under "Open".

## What could have cost money

| Found | Now |
|---|---|
| The documented model allowance per credit refused every paid run, from 1 to 20 people. The product could not have sold anything | The budget has a fixed part per run and a part per person. Production does not start with a price that cannot pay for a run |
| After an update of model prices, a call reserved at the old price could never be settled | Each call is settled at the price list it was reserved with |
| A model charge without a clear result had no operator command | List, release and accept commands, with a reference and an audit entry |
| Buyers of a credit pack were told "up to 20 people per run", but got 2 without a subscription | A pack gives the size it is sold with, until it is refunded in full |
| No plan included runs on a schedule, so nobody could buy a feature that worked | Included in Pro Team and Agency & Scale. The plan settings can change this |
| Four offered settings did nothing | Removed. A test finds the next one |
| Closing a workspace after a failed or refunded payment did not cancel the subscription at Whop, so it could go on charging. Found by an outside reviewer | Every membership that may still charge is cancelled before anything is deleted |
| Adapters for other model providers with invented prices were still selectable | Removed |
| Load tests in the production setup could not run, and neither could the PDF export | Both are jobs of the worker |

## What could have harmed a customer's site or data

| Found | Now |
|---|---|
| Nine kinds of browser requests and WebSockets opened by a page's own workers passed around the read-only guard | All go through one guard, tested one by one in a real browser |
| Load tests trusted a proof of ownership that was up to 30 days old, and a run did not notice a cancelled load test | The proof is checked again at the start and during the test. Cancelling stops the traffic within seconds |
| The limit on open connections could be passed by a fast burst | Counted before the connection opens |
| The API answered "done" before the database had saved, on about 50 routes | The answer is sent after the commit |
| Keyboard choices could name controls outside the allowed pages | Filtered like links |
| Whether raw recordings of pages are allowed depended on the name of the environment | An explicit setting that production refuses |
| A mail server for a removed feature ran inside the production API and kept every message in memory | Removed |
| Direct page reads had no size limit, and a page could flood the worker with events, requests or memory | Limits per visit. A visit that passes one ends, and visits beside it continue |
| While CrowdLens signed in with a test account, a page could use the new session to open links such as /logout or /delete, or to send changes from a background worker. The first half was found by an outside reviewer | The sign-in has the same guard as every other visit. Only the stored form may be sent |
| On a site where the owner allowed GraphQL reads, a page could hide a change inside a request that looked like a read, for example by writing two operations without a space. Found by an outside reviewer. The check of the fix showed three more ways | Requests are read by the grammar of GraphQL. Anything that it does not know, and any stored operation that the request does not show, is refused |
| In Firefox and WebKit, a page could send a change from a background worker, and Firefox also loaded embedded objects unseen. The first half was found by an outside reviewer, the second by the new test in the real browsers | Those browsers refuse both parts themselves. Pages that need them are left out of the comparison |
| When a site ended its answer by closing the connection, the outgoing proxy and the browser waited for each other until a timeout | The proxy passes the end on |
| A run crashed in its last inspection when a button on the site opened a panel. The visits were already paid for. Found by the rehearsal of the first live run | The inspection skips those states, because they were already checked at every width |
| After a worker crash, a read-only run could not continue if a visitor had pressed a harmless submit button | A step that Observe mode permits is no longer recorded as a possible change |
| A page could call a stored GraphQL operation by its number in the address, and nobody can see whether such an operation changes something. Found by an outside reviewer | At a GraphQL address the query itself must be visible, and nothing unknown may stand beside it |
| While the stored test account signed in, the sign-in page could send up to six requests of its own to the same site, and use the new session for them. Found by an outside reviewer | Each press admits one POST, and only the one that carries what was typed. A site that scrambles the password in the browser before sending it can therefore not be signed in to |
| A link that carried both a one-time code and an action such as delete was judged by the code alone. The sign-in page itself was not judged at all. The second half was found by an outside reviewer | Every part of an address is judged. Only the exact sign-in address is exempt |
| A page that failed in both Firefox and Safari but worked in Chromium was not reported. The first CI run showed it, because Firefox and WebKit could not run here | What Chromium alone shows is reported. One error in different wordings is not |
| Load permissions shared the key that signs evidence | Separate keys |

## What could have misled a customer

| Found | Now |
|---|---|
| Machine-readable exports of a failed or damaged run looked like a clean result. This turns a build green | They carry an error, and an unfinished run has no export |
| A failed run showed all its phases in green and gave no reason | The reason is shown, with what to do |
| The accuracy figures in the README were wrong | Corrected scorer, answer key and pages. See the README |
| An interview could return an invented answer when no model was available | It says that no answer is available |
| First runs marked every finding as "new since the last run" | Compared only if there is an earlier run |
| Content that moves more than 0.7 seconds after loading was often missed | The measurement waits until the page is quiet, up to 4 seconds |
| Stored test accounts were accepted, encrypted and never used | Runs sign in with them, once, through a guarded form |
| Lighthouse measured the sign-in page of a signed-in site | Skipped for signed-in runs, and the report says so |

## What could have stopped the business

| Found | Now |
|---|---|
| New signing keys had no way into the production containers | A documented rotation, tested with old data |
| The key for signing in from inside Whop had no way into production | A setting, and the app page works only with it |
| One person per workspace, and sign-in chose any workspace | Invitations, roles, removal and a workspace switch |
| The development start in the README could not work, because nothing created the database account | Fixed, and tried from an empty database to a healthy API |
| The number of open files was left to Docker, and some versions allow 1024. A few hundred live views would have stopped the API | Set for the proxy, the API and the worker |
| All four production images contained parts with known serious weaknesses. The first CI run found them | Package managers and an old helper removed, system packages updated, and the load tool built with patched libraries |
| Nothing told an operator how to make the worker's system call profile, which production requires | In the deployment guide, tried with the script's own check |

## Open

These are known and accepted for now, or need something that this review did not have.

| | Effect | What it needs |
|---|---|---|
| Accuracy with real models | Unknown | [Live validation](live-validation.md), with an approved cost limit |
| Whop, Google and S3 themselves | All tests used imitations | The sandbox checklist and the real accounts |
| CrowdLens itself in Firefox and Safari | Its interface was tested in Chromium only. The browser comparison of visited sites ran in all three | A look by hand, or the browser tests in the other two |
| Speculation rules inside a closed shadow root are not removed from a page | A browser could prefetch a link of the same site. The proxy still refuses addresses outside the scope | Accepted |
| Names in ordinary page text | They stay visible unless a form on the site revealed them | Test data. Stated in the privacy policy |
| Benchmark answers were tuned on the same pages, and the set that was once held out is no longer blind | The benchmark shows regressions only | New holdouts in the live validation |
| Request limits count per API copy | Two copies allow twice as much | A shared counter when there is a second copy |
| One database, one server | A failure means a restore | See "Growing" in the deployment guide |
| Legal pages and retention periods | Not reviewed by a lawyer | A lawyer |
| Minimum people per run, price of the 500 pack | A run with one person can cost more than its credit at the worst case | A decision after measuring |
