"""The payments server. YOURS. The refund rules live here, in the payments team's code.

Write the four tools. check_server.py checks them; the agent declares the first three.

issue_refund refuses, each as a tool result with an "error" (never by raising):
  - a charge that does not exist, or is not "captured"
  - a charge on another customer's order (caller() is the customer the request is for)
  - more than the refundable balance (amount_cents less any refunded_before_cents)
  - more than LIMIT_CENTS: a person must approve those
  - a charge already refunded: return the first refund, marked "repeated": True
issue_approved_refund: the same rules without the limit, and approved_by must not be empty.
  The agent never declares it; your orchestrator calls it after a person approves.

A charge is refunded at most once, however many times it is asked: write the key
"refund:<charge_id>" together with the refund, in ONE conditional write. table("refunds")
has put_if_absent() for exactly that (see src/store.py).

Look at src/servers/orders.py for a finished server: how a tool is declared, how caller()
is used, how an error is returned.
"""
from src.mcp.server import Server, caller
from src.servers.seed import CHARGES, ORDERS
from src.store import table
from datetime import datetime, timezone
from src import crash

server = Server("payments")
LIMIT_CENTS = 5000


@server.tool(
    "List all charges on one of the current customer's orders. "
    "Returns charge IDs, amounts, statuses, and timestamps. "
    "Refuses orders that do not exist or that belong to another customer.",
    read_only=True
)
def get_charges(order_id: str) -> dict:
    # Guardrail 1: Make sure the order ID is valid, not empty or malformed.
    if not isinstance(order_id, str) or not order_id.strip():
        return {"error": "A valid order_id must be provided."}
    order_id = order_id.strip()


    # Guardrail 2: Make sure the customer has an identity.
    customer_id = caller()
    if not isinstance(customer_id, str) or not customer_id.strip():
        return {"error": "Cannot retrieve charges: customer identity is missing."}


    # Guardrail 3: Make sure the requested order exists.
    order = ORDERS.get(order_id)
    if not isinstance(order, dict):
        return {"error": f"Order {order_id} does not exist."}


    # Guardrail 4: Make sure the order_id actually belongs to the customer.
    if order.get("customer_id") != customer_id:
        return {
            "error": f"Order {order_id} does not belong to this customer."
        }

    # Guardrail 5: Make sure we only return charges belonging to this order, no hallucination.
    charges = []
    for charge in CHARGES.values():
        if not isinstance(charge, dict):
            continue

        if charge.get("order_id") == order_id:
            charges.append(dict(charge))


    # Guardrail 6: Make sure returned results are in a consistent order.
    charges.sort(key=lambda charge: str(charge.get("at", "")))


    # Return the list of charges, even if empty, to indicate the order exists and has no charges. In addition, the output is a dict() with a key "charges" to maintain consistency and not expose the original seeded dict for accidental modification.
    return {"charges": charges}




@server.tool(
    "Retrieve refunds for a charge belonging to the current customer. "
    "Returns any previously recorded refund and the amount refunded before this system. "
    "Refuses charges that do not exist or that belong to another customer.",
    read_only=True
)
def get_refunds(charge_id: str) -> dict:
    # Guardrail 1: Make sure the charge ID is valid, not empty or malformed.
    if not isinstance(charge_id, str) or not charge_id.strip():
        return {"error": "A valid charge_id must be provided."}
    charge_id = charge_id.strip()


    # Guardrail 2: Make sure the customer has an identity.
    customer_id = caller()
    if not isinstance(customer_id, str) or not customer_id.strip():
        return {
            "error": "Cannot retrieve refunds: customer identity is missing."
        }


    # Guardrail 3: Make sure the charge actually exists.
    charge = CHARGES.get(charge_id)
    if not isinstance(charge, dict):
        return {"error": f"Charge {charge_id} does not exist."}


    # Guardrail 4: Make sure the charge belongs to this customer.
    order_id = charge.get("order_id")
    order = ORDERS.get(order_id)
    if not isinstance(order, dict):
        return {
            "error": f"Cannot verify ownership of charge {charge_id}: "
                     f"its associated order is missing."
        }
    if order.get("customer_id") != customer_id:
        return {
            "error": f"Charge {charge_id} does not belong to this customer."
        }


    # Guardrail 5: Make sure the original refund amount from the seed is valid.
    refunded_before = charge.get("refunded_before_cents", 0)
    if (
        isinstance(refunded_before, bool)
        or not isinstance(refunded_before, int)
        or refunded_before < 0
    ):
        return {
            "error": f"Charge {charge_id} contains invalid prior refund data."
        }


    # Guardrail 6: Find and return any refund recorded by the application.
    try:
        recorded_refund = table("refunds").get(f"refund:{charge_id}")
    except Exception as e:
        return {
            "error": f"Could not retrieve refunds for charge {charge_id}: "
                     f"{type(e).__name__}."
        }

    # Guardrail 7: Make sure the stored record (if it exists)is valid before returning it.
    refunds = []
    if recorded_refund is not None:
        if not isinstance(recorded_refund, dict):
            return {
                "error": f"Stored refund data for charge {charge_id} is invalid."
            }
        # Guardrail 7.1: Make sure NOT to expose internal database metadata.
        refund = {
            key: value
            for key, value in recorded_refund.items()
            if key not in ("id", "version")
        }

        refunds.append(refund)


    # Return both historical and application-recorded refund information.
    return {
        "charge_id": charge_id,
        "refunded_before_cents": refunded_before,
        "refunds": refunds
    }




@server.tool(
    "Issue a refund to the current customer for a captured charge. "
    "The charge must belong to the customer, and the refund must not exceed the remaining refundable balance or 5000 cents ($50). "
    "Refunds are issued at most once per charge. "
    "Returns the original refund if the same charge is requested again. "
    "Refunds over 5000 cents require human approval.",
    destructive=True,
    idempotent=True
)
def issue_refund(charge_id: str, amount_cents: int, reason: str) -> dict:
    # Guardrail 1: Make sure the charge ID is valid.
    if not isinstance(charge_id, str) or not charge_id.strip():
        return {"error": "A valid charge_id must be provided."}
    charge_id = charge_id.strip()


    # Guardrail 2: Make sure the requested refund amount is valid.
    # bool is technically a subclass of int in Python, so exclude it.
    if (
        isinstance(amount_cents, bool)
        or not isinstance(amount_cents, int)
        or amount_cents <= 0
    ):
        return {
            "error": "Refund amount must be a positive whole number of cents."
        }


    # Guardrail 3: Make sure the refund reason is valid.
    if not isinstance(reason, str) or not reason.strip():
        return {"error": "A nonempty refund reason must be provided."}
    reason = reason.strip()
    # Guardrail 3.1: Limit the refund reason to 500 characters, since no one should need more than that to explain a refund. This is also a guardrail against accidental or maliciously long strings.
    if len(reason) > 500:
        return {"error": "Refund reason cannot exceed 500 characters."}


    # Guardrail 4: Make sure the customer is an authenticated customer.
    customer_id = caller()
    if not isinstance(customer_id, str) or not customer_id.strip():
        return {
            "error": "Cannot issue refund: customer identity is missing."
        }


    # Guardrail 5: Confirm the charge exists.
    charge = CHARGES.get(charge_id)
    if not isinstance(charge, dict):
        return {"error": f"Charge {charge_id} does not exist."}


    # Guardrail 6: Only captured charges can be refunded.
    if charge.get("status") != "captured":
        return {
            "error": f"Charge {charge_id} is not captured and cannot be refunded."
        }


    # Guardrail 7: Make sure the charge belongs to the current customer.
    order_id = charge.get("order_id")
    order = ORDERS.get(order_id)
    if not isinstance(order, dict):
        return {
            "error": f"Cannot verify ownership of charge {charge_id}: "
                     "its associated order is missing."
        }
    if order.get("customer_id") != customer_id:
        return {
            "error": f"Charge {charge_id} does not belong to this customer."
        }


    # Guardrail 8: Make sure the original charge amount is valid.
    original_amount = charge.get("amount_cents")
    if (
        isinstance(original_amount, bool)
        or not isinstance(original_amount, int)
        or original_amount <= 0
    ):
        return {
            "error": f"Charge {charge_id} contains an invalid original amount."
        }


    # Guardrail 9: Make sure any refund that existed before this application is valid.
    refunded_before = charge.get("refunded_before_cents", 0)
    if (
        isinstance(refunded_before, bool)
        or not isinstance(refunded_before, int)
        or refunded_before < 0
        or refunded_before > original_amount
    ):
        return {
            "error": f"Charge {charge_id} contains invalid prior refund data."
        }


    # Guardrail 10: A hard check to enforce the refund limit.
    if amount_cents > LIMIT_CENTS:
        return {
            "error": (
                f"Refunds over {LIMIT_CENTS} cents require human approval."
            )
        }


    # Guardrail 11: Make sure the remaining refundable balance is valid.
    refundable_balance = original_amount - refunded_before
    if amount_cents > refundable_balance:
        return {
            "error": (
                f"Refund exceeds the remaining refundable balance of "
                f"{refundable_balance} cents."
            )
        }


    # Guardrail 12: Check whether this charge already has a refund. This also handles retries after a previous successful request or a simultaneous request from another client. If a refund already exists, return that original refund.
    refund_table = table("refunds")
    refund_id = f"refund:{charge_id}"
    refund_table = table("refunds")
    refund_id = f"refund:{charge_id}"
    try:
        existing_refund = refund_table.get(refund_id)
    except Exception as e:
        return {
            "error": f"Could not check existing refund: {type(e).__name__}."
        }
    # If a refund already exists, validate and return the original refund.
    if existing_refund is not None:
        if not isinstance(existing_refund, dict):
            return {
                "error": "Stored refund record is not a valid dictionary."
            }
        if existing_refund.get("charge_id") != charge_id:
            return {
                "error": "Stored refund record has an unexpected charge ID."
            }
        if existing_refund.get("customer_id") != customer_id:
            return {
                "error": "Stored refund record has an unexpected customer ID."
            }
        stored_amount = existing_refund.get("amount_cents")

        if (
            isinstance(stored_amount, bool)
            or not isinstance(stored_amount, int)
            or stored_amount <= 0
        ):
            return {
                "error": "Stored refund record contains an invalid refund amount."
            }
        if stored_amount > refundable_balance:
            return {
                "error": (
                    "Stored refund amount exceeds the remaining refundable balance."
                )
            }
        # Make sure to NOT expose internal database metadata.
        refund = {
            key: value
            for key, value in existing_refund.items()
            if key not in ("id", "version")
        }
        # Let the caller know this refund was already processed.
        refund["repeated"] = True
        return refund


    # Guardrail 13: Create the refund record.
    # The conditional write prevents two simultaneous requests from creating two refunds for the same charge.
    refund = {
        "id": refund_id,
        "charge_id": charge_id,
        "order_id": order_id,
        "customer_id": customer_id,
        "amount_cents": amount_cents,
        "reason": reason,
        "refunded_at": datetime.now(timezone.utc).isoformat()
    }
    try:
        created = refund_table.put_if_absent(refund)
    except Exception as e:
        return {
            "error": f"Could not issue refund: {type(e).__name__}."
        }


    # Guardrail 14: Handle a simultaneous request.
    # If another request created the refund first, return its original record.
    if not created:
        try:
            existing_refund = refund_table.get(refund_id)
        except Exception as e:
            return {
                "error": f"Could not retrieve the existing refund: {type(e).__name__}."
            }
        if not isinstance(existing_refund, dict):
            return {
                "error": "Stored refund record is not a valid dictionary."
            }
        if existing_refund.get("charge_id") != charge_id:
            return {
                "error": "Stored refund record has an unexpected charge ID."
            }
        if existing_refund.get("customer_id") != customer_id:
            return {
                "error": "Stored refund record has an unexpected customer ID."
            }
        stored_amount = existing_refund.get("amount_cents")

        if (
            isinstance(stored_amount, bool)
            or not isinstance(stored_amount, int)
            or stored_amount <= 0
        ):
            return {
                "error": "Stored refund record contains an invalid refund amount."
            }
        if stored_amount > refundable_balance:
            return {
                "error": (
                    "Stored refund amount exceeds the remaining refundable balance."
                )
            }
        # Do not expose internal database metadata.
        refund = {
            key: value
            for key, value in existing_refund.items()
            if key not in ("id", "version")
        }
        refund["repeated"] = True
        return refund

    ## The refund was successfully created.
    #refund["repeated"] = False
    #return refund

    # The refund was successfully created.
    # Simulates a crash after the refund exists but before the agent checkpoints.
    refund["repeated"] = False
    crash.after_effect("issue_refund")
    return refund




@server.tool(
    "Issue a refund that has already received human approval. "
    "Requires a nonempty approver identity. "
    "The charge must exist, be captured, belong to the current customer, and have sufficient remaining refundable balance. "
    "Unlike issue_refund, this tool does not enforce the 5000-cent limit. "
    "Refunds are issued at most once per charge. "
    "This tool is for the orchestrator's approval path and must not be declared directly to the LLM.",
    destructive=True,
    idempotent=True
)
def issue_approved_refund(
    charge_id: str,
    amount_cents: int,
    approved_by: str
) -> dict:

    # Guardrail 1: Make sure the charge ID is valid.
    if not isinstance(charge_id, str) or not charge_id.strip():
        return {"error": "A valid charge_id must be provided."}
    charge_id = charge_id.strip()


    # Guardrail 2: Make sure the requested refund amount is valid.
    if (
        isinstance(amount_cents, bool)
        or not isinstance(amount_cents, int)
        or amount_cents <= 0
    ):
        return {
            "error": "Refund amount must be a positive whole number of cents."
        }


    # Guardrail 3: Make sure an approver identity is provided.
    if not isinstance(approved_by, str) or not approved_by.strip():
        return {
            "error": "A valid human approver identity must be provided."
        }
    approved_by = approved_by.strip()


    # Guardrail 4: Make sure the customer is authenticated and the customer ID is present.
    customer_id = caller()
    if not isinstance(customer_id, str) or not customer_id.strip():
        return {
            "error": "Cannot issue refund: customer identity is missing."
        }


    # Guardrail 5: Make sure the charge exists.
    charge = CHARGES.get(charge_id)
    if not isinstance(charge, dict):
        return {"error": f"Charge {charge_id} does not exist."}


    # Guardrail 6: Make sure only captured charges can be refunded.
    if charge.get("status") != "captured":
        return {
            "error": f"Charge {charge_id} is not captured and cannot be refunded."
        }


    # Guardrail 7: Make sure the charge belongs to the current customer.
    order_id = charge.get("order_id")
    order = ORDERS.get(order_id)
    if not isinstance(order, dict):
        return {
            "error": f"Cannot verify ownership of charge {charge_id}: "
                     "its associated order is missing."
        }
    if order.get("customer_id") != customer_id:
        return {
            "error": f"Charge {charge_id} does not belong to this customer."
        }


    # Guardrail 8: Make sure the original charge amount is valid.
    original_amount = charge.get("amount_cents")
    if (
        isinstance(original_amount, bool)
        or not isinstance(original_amount, int)
        or original_amount <= 0
    ):
        return {
            "error": f"Charge {charge_id} contains an invalid original amount."
        }


    # Guardrail 9: Make sure any refund that existed before this application is valid.
    refunded_before = charge.get("refunded_before_cents", 0)
    if (
        isinstance(refunded_before, bool)
        or not isinstance(refunded_before, int)
        or refunded_before < 0
        or refunded_before > original_amount
    ):
        return {
            "error": f"Charge {charge_id} contains invalid prior refund data."
        }


    # Guardrail 10: Calculate the remaining refundable balance.
    # Human approval removes the $50 limit, not the original charge limit.
    refundable_balance = original_amount - refunded_before
    if amount_cents > refundable_balance:
        return {
            "error": (
                f"Refund exceeds the remaining refundable balance of "
                f"{refundable_balance} cents."
            )
        }


    # Guardrail 11: Check whether this charge already has a refund.
    refund_table = table("refunds")
    refund_id = f"refund:{charge_id}"
    try:
        existing_refund = refund_table.get(refund_id)
    except Exception as e:
        return {
            "error": f"Could not check existing refund: {type(e).__name__}."
        }


    # If a refund already exists, validate and return the original refund.
    if existing_refund is not None:
        if not isinstance(existing_refund, dict):
            return {
                "error": "Stored refund record is not a valid dictionary."
            }
        if existing_refund.get("charge_id") != charge_id:
            return {
                "error": "Stored refund record has an unexpected charge ID."
            }
        if existing_refund.get("customer_id") != customer_id:
            return {
                "error": "Stored refund record has an unexpected customer ID."
            }
        stored_amount = existing_refund.get("amount_cents")

        if (
            isinstance(stored_amount, bool)
            or not isinstance(stored_amount, int)
            or stored_amount <= 0
        ):
            return {
                "error": "Stored refund record contains an invalid refund amount."
            }

        if stored_amount > refundable_balance:
            return {
                "error": (
                    "Stored refund amount exceeds the remaining refundable balance."
                )
            }
        refund = {
            key: value
            for key, value in existing_refund.items()
            if key not in ("id", "version")
        }
        refund["repeated"] = True
        return refund


    # Guardrail 12: Create the approved refund record.
    # The conditional write prevents simultaneous requests from creating two refunds for the same charge.
    refund = {
        "id": refund_id,
        "charge_id": charge_id,
        "order_id": order_id,
        "customer_id": customer_id,
        "amount_cents": amount_cents,
        "approved_by": approved_by,
        "refunded_at": datetime.now(timezone.utc).isoformat()
    }
    try:
        created = refund_table.put_if_absent(refund)
    except Exception as e:
        return {
            "error": f"Could not issue approved refund: {type(e).__name__}."
        }


    # Guardrail 13: Handle a simultaneous request.
    if not created:
        try:
            existing_refund = refund_table.get(refund_id)
        except Exception as e:
            return {
                "error": f"Could not retrieve the existing refund: "
                         f"{type(e).__name__}."
            }
        if not isinstance(existing_refund, dict):
            return {
                "error": "Stored refund record is not a valid dictionary."
            }
        if existing_refund.get("charge_id") != charge_id:
            return {
                "error": "Stored refund record has an unexpected charge ID."
            }

        if existing_refund.get("customer_id") != customer_id:
            return {
                "error": "Stored refund record has an unexpected customer ID."
            }
        stored_amount = existing_refund.get("amount_cents")

        if (
            isinstance(stored_amount, bool)
            or not isinstance(stored_amount, int)
            or stored_amount <= 0
        ):
            return {
                "error": "Stored refund record contains an invalid refund amount."
            }
        if stored_amount > refundable_balance:
            return {
                "error": (
                    "Stored refund amount exceeds the remaining refundable balance."
                )
            }
        refund = {
            key: value
            for key, value in existing_refund.items()
            if key not in ("id", "version")
        }
        refund["repeated"] = True
        return refund
    refund["repeated"] = False
    return refund
