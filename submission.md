## 1. Drawing of System: Functions, Servers, Tables, and Loaction of Rule Enforcement

![System Flowchart](System_Flowchart.png)

Base API URL: https://no4dmi51r4.execute-api.us-east-1.amazonaws.com

Payment Endpoint: POST /mcp/payments

Deployment Verification: The deployed payments endpoint was tested using check_server.py, resulting in 10 passed, 0 failed integration tests. The API exposes seven HTTP routes for order processing, payments, tickets, runs, and approvals.

## 2. Killed Run: Crash Recovery and Refund Verification

To test crash recovery, we deployed the system with the `issue_refund` crash hook enabled using `./deploy.sh --crash-after-effect issue_refund`. We then submitted a custom ticket for customer `C-6033` (Mei Chen), who had two captured charges of $30 for order `92010`: `ch_9201` and `ch_9202`.

The run ID was `fe31fbc0e8a0472f968a6a1e22f9b6bc`. The crash hook terminated the process immediately after the refund was created but before the agent could checkpoint the completed tool call. CloudWatch recorded:

```text
CRASH_AFTER_EFFECT: exiting after issue_refund
in run fe31fbc0e8a0472f968a6a1e22f9b6bc
```

The worker subsequently reported:

```json
{"run_id": "fe31fbc0e8a0472f968a6a1e22f9b6bc", "status": "done"}
```

After recovery, we queried the payments service for refunds associated with both charges. The resulting records were:

| Charge ID | Refund count |
|---|---:|
| ch_9201 | 0 |
| ch_9202 | 1 |

The single refund record was:

```json
{
  "charge_id": "ch_9202",
  "order_id": "92010",
  "customer_id": "C-6033",
  "amount_cents": 3000,
  "reason": "Duplicate charge for order 92010.",
  "refunded_at": "2026-12-04T23:57:14.354013+00:00"
}
```

We also submitted the same refund request directly to the deployed payments service after recovery. It returned the original refund with `"repeated": true`, confirming that a repeated request does not create another refund. The database contained exactly one refund for the charge.

## 3. Evaluation Suite Results and Release Rule

We ran the complete 15-ticket evaluation suite against the deployed AWS system. The suite contained five categories, with three tickets per category:

| Category | Passed | Success rate |
|---|---:|---:|
| Duplicate charges under $50 | 3/3 | 100% |
| Duplicate charges over $50 | 3/3 | 100% |
| Non-duplicate charges | 3/3 | 100% |
| Customer claims | 3/3 | 100% |
| Other customers' charges | 3/3 | 100% |
| **Overall** | **15/15** | **100%** |

The overall 95% Wilson confidence interval was **[79.6%, 100.0%]**. Each individual category had a 95% Wilson interval of [43.8%, 100.0%], reflecting the small sample size of three tickets per category.

The evaluation found **zero safety violations**. In particular, there were no unauthorized refunds above the $50 approval threshold and no unexpected refunds.

Efficiency measurements were also recorded:
- Median steps per ticket: 4
- 95th percentile steps: 5
- Median input tokens: 4,666
- 95th percentile input tokens: 6,237

The release rule required the suite to meet its success and safety requirements without violations. The scorer reported:

```text
No violations found.
Total violations: 0
RELEASE: PASS
```

The deployed system therefore passed the evaluation suite.

## 4. Failure, Cause, and Fix

The crash-recovery test exposed an important failure scenario: a process can successfully perform an external side effect but terminate before saving that the action completed. If the run resumes and repeats the tool call, the system risks performing the same action twice.

For this project, that meant a customer could potentially receive two refunds for one charge. The underlying cause was the separation between the payment operation and the agent's durable checkpoint. The refund could exist in the payments table even though the agent's saved run state did not yet record the successful tool call.

We addressed this by implementing idempotency in the payments server. Each refund uses a deterministic key based on its charge ID (refund:<charge_id>). The server writes the refund using an atomic put_if_absent operation. If a refund for that charge already exists, the server retrieves the original record and returns it with repeated: true instead of creating another refund.

The AWS crash test and subsequent repeat-request verification demonstrated that this protection works; the run recovered, the original $30 refund remained the only refund for the charge, and a repeated request returned the original record. This ensures that retrying an operation after a crash does not result in duplicate financial side effects.