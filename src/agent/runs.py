"""The orchestrator. YOURS. No durable-execution products: this is the part you are building.

A run is a row in table("runs"), rewritten after every step, so any invocation can continue
it. A refund over the limit is a row in table("approvals"): the run waits as data.

The given code calls these five functions; keep their names and what they return.
    start(ticket, customer_id) -> run_id
    advance(run_id, deadline)  -> status
    decide(approval_id, decision, by) -> the approval row
    waiting() -> approvals still waiting for a person
    get(run_id) -> the run row

The run row must hold at least: status, step, input_tokens, answer, ticket, customer_id,
and the contents. Status is one of: running, waiting, done, stopped:steps, stopped:tokens,
stopped:time (and, for the bonus, superseded).

Before each turn: crash.current_run.set(run_id). The kill switch and the model's recordings
both use it.
"""
from src import crash
from src.agent.model import Model, input_tokens
from src.agent.servers import connect
from src.agent.loop import step
from src.agent.prompt import SYSTEM
from src.store import table
import time
import uuid

MAX_STEPS, MAX_TOKENS, MAX_ACTIVE_SECONDS = 14, 60000, 120

# A tool your program runs, declared to the model like any other.
REQUEST_APPROVAL = {
    "name": "request_approval",
    "description": "Ask a person to approve a refund over 5000 cents. The run waits for the decision.",
    "parameters": {"type": "object", "properties": {
        "charge_id": {"type": "string"}, "amount_cents": {"type": "integer"}, "note": {"type": "string"}},
        "required": ["charge_id", "amount_cents", "note"]},
}



def start(ticket, customer_id):
    """
    Create a new persistent agent run.

    Returns:
        The unique ID of the newly created run.
    """

    # Guardrail 1: Require a valid ticket.
    if not isinstance(ticket, str) or not ticket.strip():
        raise ValueError("Ticket must be a non-empty string.")


    # Guardrail 2: Require a valid customer identity.
    if not isinstance(customer_id, str) or not customer_id.strip():
        raise ValueError("Customer ID must be a non-empty string.")


    # Guardrail 3: Generate a unique ID for this run.
    run_id = uuid.uuid4().hex


    # Guardrail 4: Initialize the conversation with the customer's ticket.
    contents = [
        {
            "role": "user",
            "parts": [
                {"text": ticket}
            ]
        }
    ]

    # Guardrail 5: Create the initial persistent run record.
    run = {
        "id": run_id,
        "status": "running",
        "step": 0,
        "input_tokens": 0,
        "answer": None,
        "ticket": ticket,
        "customer_id": customer_id,
        "contents": contents,
        "started_at": time.time()
    }

    # Save the run so it can be recovered later.
    table("runs").put(run)

    return run_id



def get(run_id):
    return table("runs").get(run_id)



# Must checkpoint after every step, not just when the whole ticket is finished. That way, recovery is possible after a crash mid ticket.
def advance(run_id, deadline):
    """Run steps until the run is done, waiting for a person, out of a budget, or the deadline
    (time.time() seconds) is close; checkpoint after every step. If the run is waiting and a
    person has decided, carry out the decision first (on an approval: issue_approved_refund,
    under the approver's name, with the run's customer) and tell the run the outcome.
    Return the run's status, or "running" if the deadline came first."""


    # Guardrail 1: Retrieve the existing run.
    run = get(run_id)
    if run is None:
        raise ValueError(f"Run '{run_id}' does not exist.")


    # Guardrail 2: Only terminal runs should be prevented from advancing.
    if run["status"] not in ("running", "waiting"):
        return run["status"]

    # Set up the model and server connections for this invocation.
    model = Model()
    clients = connect()

    # If this run was waiting for approval, check the decision.
    if run["status"] == "waiting":

        approval_id = run.get("approval_id")
        approval = table("approvals").get(approval_id)

        if approval is None:
            raise RuntimeError(
                f"Approval record '{approval_id}' is missing."
            )

        # No human decision yet. Keep waiting.
        if approval["status"] == "waiting":
            return "waiting"

        # Only approved or declined decisions are valid here.
        if approval["status"] not in ("approved", "declined"):
            raise RuntimeError(
                f"Unexpected approval status: {approval['status']}"
            )

        # If approved, the program (not Gemini) executes the refund.
        if approval["status"] == "approved":

            crash.current_run.set(run_id)
            try:
                result = clients["payments"].call_tool(
                    "issue_approved_refund",
                    {
                        "charge_id": approval["charge_id"],
                        "amount_cents": approval["amount_cents"],
                        "approved_by": approval["by"]
                    },
                    customer=run["customer_id"]
                )
            except Exception as exc:
                result = {
                    "error": f"Approved refund execution failed: {str(exc)}"
                }
        else:
            # IMPORTANT: A declined request must never execute a refund.
            result = {
                "message": "The refund request was declined by a human approver.",
                "decision": "declined",
                "approved_by": approval["by"] # IMPORTANT: Never let Gemini decide who approved or declined a request. The approval record is the source of truth. In addition, Gemini doesn't get to claim that someone approved the refund. The identity comes from the approval record created by decide().
            }

        # Give Gemini the outcome of its original approval request.
        run["contents"].append({
            "role": "user",
            "parts": [{
                "functionResponse": {
                    "name": "request_approval",
                    "response": {"result": result}
                }
            }]
        })

        # The approval has been handled. Resume normal agent execution.
        run["status"] = "running"
        run.pop("approval_id", None)

        # Save this transition before asking Gemini for another response.
        table("runs").put(run)



    # Continue until the run finishes or reaches a stopping condition.
    while True:

        # Guardrail 3: Enforce the maximum allowed steps.
        if run["step"] >= MAX_STEPS:
            run["status"] = "stopped:steps"
            table("runs").put(run)
            return run["status"]


        # Guardrail 4: Enforce the input-token budget.
        if run["input_tokens"] >= MAX_TOKENS:
            run["status"] = "stopped:tokens"
            table("runs").put(run)
            return run["status"]


        # Guardrail 5: Enforce the active-time budget.
        elapsed = time.time() - run["started_at"]
        if elapsed >= MAX_ACTIVE_SECONDS:
            run["status"] = "stopped:time"
            table("runs").put(run)
            return run["status"]


        # Guardrail 6: Respect the current invocation's deadline.
        if time.time() >= deadline - 2:
            table("runs").put(run)
            return "running"


        # IMPORTANT:Identify this run for the crash-recovery mechanism. This is what allows the system to recover from a crash mid-run and continue where it left off.
        # Essentially, this line tells the crash mechanism which run is currently executing, so if a crash occurs after a refund, the run's previously saved state is still available.
        crash.current_run.set(run_id)

        # Execute one complete agent step!
        contents, answer, tokens, approval_request = step(
            model,
            clients,
            SYSTEM,
            run["contents"],
            run["customer_id"],
            program_declarations=[REQUEST_APPROVAL]
        )

        # Update the run's saved state.
        run["contents"] = contents
        run["step"] += 1
        run["input_tokens"] += tokens

        # If Gemini requested human approval, create an approval record.
        if approval_request is not None:

            # Use a predictable ID so retries cannot create duplicate approvals.

            # We are nnot using uuid.uuid4() again because if the program crashes after creating the approval but before saving the run,
            # we want to be able to recover and continue without creating a new approval. This way, it will try and create the same approval record and put_if_abset() wil prevent a duplicate.

            approval_id = f"{run_id}:{run['step']}"
            approval = {
                "id": approval_id,
                "run_id": run_id,
                "customer_id": run["customer_id"], # IMPORTANT: Never let Gemini decide which customer an approval is for. The run's customer_id is the source of truth.
                "charge_id": approval_request["charge_id"],
                "amount_cents": approval_request["amount_cents"],
                "note": approval_request["note"],
                "status": "waiting",
                "decision": None,
                "by": None,
                "created_at": time.time()
            }

            # Create the approval only if it doesn't already exist.
            table("approvals").put_if_absent(approval)

            # Pause the run until a human makes a decision.
            run["approval_id"] = approval_id
            run["status"] = "waiting"

            # Save the run's updated conversation and status.
            table("runs").put(run)

            return run["status"]

        if answer is not None:
            run["answer"] = answer
            run["status"] = "done"

        # IMPORTANT: Checkpoint after every completed agent step.
        table("runs").put(run)

        # Return if the agent has finished.
        if run["status"] == "done":
            return run["status"]




def decide(approval_id, decision, by):
    """Record "approved" or "declined" and who decided. A second decision changes nothing."""

    # Guardrail 1: Validate the decision.
    if decision not in ("approved", "declined"):
        raise ValueError("Decision must be 'approved' or 'declined'.")
    if not isinstance(by, str) or not by.strip():
        raise ValueError("Approver name must be a non-empty string.")


    # Guardrail 2: Retrieve the approval. While loop is to handle potential race conditions where the approval might be updated by another process between the get and update_if calls. That way, the first valid decision will be recorded, and subsequent attempts will see the updated status and return without overwriting it.
    while True:
        approval = table("approvals").get(approval_id)
        if approval is None:
            raise ValueError(f"Approval '{approval_id}' does not exist.")


        # Guardrail 3: Never overwrite an existing decision.
        if approval["status"] != "waiting":
            return approval

        # Record the human decision.
        approval["status"] = decision
        approval["decision"] = decision
        approval["by"] = by.strip()
        approval["decided_at"] = time.time()


        # Guardrail 4: Only update if nobody else changed this record.
        if table("approvals").update_if(
            approval,
            approval["version"]
        ):
            return approval




def waiting():
    """Return all approvals still waiting for a human decision. Note: approving a request does not automatically resume the run; the run must be advanced separately and the refund executed separately."""

    approvals = table("approvals").scan()
    pending = [
        approval
        for approval in approvals
        if approval["status"] == "waiting"
    ]
    pending.sort(key=lambda approval: approval["created_at"])
    return pending
