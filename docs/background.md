# Background

This is an independent prototype that I wrote on my own. All data in this repository is synthetic. It is not affiliated with, reviewed by, or built with any input from Rational or any other company.

## Why this matters to Rational

I built this after reading what Rational publishes about its own product. These are the points I relied on, each from a page I read:

- Their reconciliation workflow map lists the steps as record comparison, exception explanation, sign-off routing, materiality rules, human sign-off and audit trail, with bank records and ledger records as inputs (https://rational.to/ai-accounting-workflow-maps.html).
- Their product page says the agents prepare matches and schedules for reconciliations and month-end close and "bring exceptions back for review" (https://rational.to/product.html).
- Their integrations page says work comes in through "inboxes, documents, exports, and available APIs" and that posting stays behind a human gate (https://rational.to/ai-accounting-integrations.html).
- Their post on controls says an audit trail should keep, at minimum, "source document references, extracted facts, rule basis, suggested action, reviewer, approval state, and timestamps" (https://rational.to/blog/ai-accounting-controls-audit-trails.html).

So the upgrade is aimed at those four things: exports as input, an explanation and an owner for every exception, a size rule for who signs, and an audit record with exactly those seven fields. I do not know how Rational implements any of this, and nothing here is a claim about their system.
