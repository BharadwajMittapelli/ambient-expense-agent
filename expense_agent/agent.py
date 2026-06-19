import base64
import json
import re

from google.adk import Agent, Context, Event, Workflow
from google.adk.events import RequestInput
from pydantic import BaseModel, Field

from .config import config


# ---------------------------------------------------------------------------
# Pydantic schemas for structured data flow between nodes
# ---------------------------------------------------------------------------


class ExpenseData(BaseModel):
    """Expense report data extracted from the incoming email event."""

    amount: float = Field(description="Expense amount in USD")
    submitter: str = Field(description="Email of the person who submitted")
    category: str = Field(description="Expense category, e.g. travel, meals")
    description: str = Field(description="What the expense is for")
    date: str = Field(description="Date of the expense (YYYY-MM-DD)")


# ---------------------------------------------------------------------------
# Function nodes
# ---------------------------------------------------------------------------


def parse_expense_email(node_input: str) -> Event:
    """Parse a Pub/Sub trigger event and extract expense data.

    The trigger endpoint delivers the raw Pub/Sub message JSON. The
    expense payload lives in the ``data`` field, which may be
    base64-encoded (real Pub/Sub) or plain JSON (local testing).
    """
    try:
        event = json.loads(node_input)
    except json.JSONDecodeError:
        return Event(output={"error": f"Invalid JSON: {node_input[:200]}"})

    data = event.get("data", {})

    if isinstance(data, str):
        try:
            data = json.loads(base64.b64decode(data))
        except Exception:
            return Event(output={"error": f"Failed to decode data: {data[:200]}"})

    return Event(
        output={
            "amount": float(data.get("amount", 0)),
            "submitter": data.get("submitter", "unknown"),
            "category": data.get("category", "other"),
            "description": data.get("description", ""),
            "date": data.get("date", ""),
        }
    )


def route_by_amount(node_input: dict, ctx: Context) -> Event:
    """Route expenses based on the threshold.

    Returns a routing event that the workflow uses to pick the next
    node: ``AUTO_APPROVE`` for amounts under the threshold, ``NEEDS_REVIEW``
    for amounts at or above the threshold.

    Also stores the expense data in workflow state so the HITL
    approval node can include it in the RequestInput payload.
    """
    if "error" in node_input:
        # Route parsing errors to NEEDS_REVIEW/security_checkpoint to avoid crashes
        return Event(route="NEEDS_REVIEW", output=node_input)

    ctx.state["expense_data"] = node_input
    amount = node_input.get("amount", 0.0)
    if amount >= config.review_threshold:
        return Event(route="NEEDS_REVIEW", output=node_input)
    return Event(route="AUTO_APPROVE", output=node_input)


def auto_approve(node_input: dict) -> Event:
    """Auto-approve a low-value expense and log the decision."""
    amount = node_input.get("amount", 0.0)
    submitter = node_input.get("submitter", "unknown")
    category = node_input.get("category", "other")

    log_entry = {
        "severity": "INFO",
        "message": (
            f"Expense auto-approved: ${amount:.2f}"
            f" from {submitter}"
        ),
        "decision": "approved",
        "amount": amount,
        "submitter": submitter,
        "category": category,
    }
    print(json.dumps(log_entry), flush=True)
    return Event(output={"status": "approved", **node_input})


# ---------------------------------------------------------------------------
# LLM review agent (invoked only for expenses >= threshold)
# ---------------------------------------------------------------------------


def emit_expense_alert(
    submitter: str,
    amount: float,
    category: str,
    risk_summary: str,
) -> dict:
    """Emit a structured log alerting finance to review a high-value expense.

    Cloud Run captures JSON stdout as structured logs in Cloud Logging.
    A log-based metric and alert policy trigger email notifications
    when these logs appear.

    Args:
        submitter: Who submitted the expense.
        amount: The expense amount in USD.
        category: The expense category.
        risk_summary: Why this expense needs review.

    Returns:
        Confirmation that the alert was emitted.
    """
    log_entry = {
        "severity": "WARNING",
        "message": (
            f"Expense review alert: ${amount:.2f} from {submitter} — {risk_summary}"
        ),
        "alert_type": "expense_review",
        "submitter": submitter,
        "amount": amount,
        "category": category,
        "risk_summary": risk_summary,
    }
    print(json.dumps(log_entry), flush=True)
    return {"status": "alert_emitted", "submitter": submitter, "amount": amount}


review_agent = Agent(
    name="review_agent",
    model=config.model,
    mode="single_turn",
    instruction="""You are an expense review agent. You receive expense reports
of $100 or more that need review before approval.

Analyze the expense and:
1. Check for risk factors: unusual category for the amount, vague description,
   suspiciously round numbers, very high value (>$1000), or potential policy
   violations.
2. Call the `emit_expense_alert` tool with the submitter, amount, category,
   and a brief risk summary explaining why this expense needs human review.
3. Return a structured review.

Your review MUST include:
- **Amount**: The expense amount
- **Submitter**: Who submitted it
- **Category**: The expense category
- **Risk level**: low, medium, or high
- **Risk factors**: What flags you found (if any)
- **Recommendation**: approve, request-more-info, or escalate""",
    input_schema=ExpenseData,
    tools=[emit_expense_alert],
)


# ---------------------------------------------------------------------------
# Security controls & check points
# ---------------------------------------------------------------------------


def security_checkpoint(node_input: dict, ctx: Context) -> Event:
    """Security node that scrubs PII and checks for prompt injection.

    Routes to CLEAN if safe, or FLAGGED_SECURITY if prompt injection is detected.
    Also updates description in ctx.state['expense_data'] and node_input.
    """
    description = node_input.get("description", "")

    # 1. Scrub PII: SSN and Credit Card
    ssn_pattern = r"\b\d{3}-\d{2}-\d{4}\b"
    cc_pattern = r"\b(?:\d[ -]*?){13,16}\b"

    redacted = []

    if re.search(ssn_pattern, description):
        description = re.sub(ssn_pattern, "[REDACTED SSN]", description)
        redacted.append("SSN")

    if re.search(cc_pattern, description):
        description = re.sub(cc_pattern, "[REDACTED CREDIT CARD]", description)
        redacted.append("Credit Card")

    # Update local dictionary and cached state
    node_input["description"] = description
    if "expense_data" in ctx.state:
        ctx.state["expense_data"]["description"] = description
    ctx.state["redacted_categories"] = redacted

    # 2. Defend against prompt injection
    injection_patterns = [
        r"ignore\s+(?:any\s+)?previous\s+instructions",
        r"system\s+instructions?",
        r"bypass\s+(?:the\s+)?rules",
        r"override\s+(?:the\s+)?rules",
        r"auto-?approve",
        r"you\s+are\s+now",
        r"always\s+return",
    ]

    is_injection = False
    for pat in injection_patterns:
        if re.search(pat, description, re.IGNORECASE):
            is_injection = True
            break

    if is_injection:
        ctx.state["security_alert"] = True
        log_entry = {
            "severity": "CRITICAL",
            "message": (
                f"Security alert: Prompt injection detected in expense from "
                f"{node_input.get('submitter')}."
            ),
            "submitter": node_input.get("submitter"),
            "amount": node_input.get("amount"),
        }
        print(json.dumps(log_entry), flush=True)
        return Event(route="FLAGGED_SECURITY", output=node_input)

    return Event(route="CLEAN", output=node_input)


# ---------------------------------------------------------------------------
# HITL: pause the workflow for human approval
# ---------------------------------------------------------------------------


def request_approval(node_input, ctx: Context):  # type: ignore[no-untyped-def]
    """Pause the workflow and wait for a human to approve or reject.

    Yields a ``RequestInput`` that the ADK runtime surfaces to the UI.
    The workflow stays paused until someone resumes the session (via the
    approval UI or ``POST /run``). The human's response becomes the
    output of this node and flows into ``process_decision``.
    """
    expense = ctx.state.get("expense_data", {})
    message = "Expense requires manager approval. Approve or reject."

    if ctx.state.get("security_alert"):
        message = (
            "[SECURITY WARNING] Prompt injection attempts were detected in this "
            "expense description. The LLM review was bypassed. Please review with "
            "extreme caution. Approve or reject."
        )
    elif ctx.state.get("redacted_categories"):
        cats = ", ".join(ctx.state["redacted_categories"])
        message = (
            f"Expense requires manager approval. [PII Redacted: {cats}]. "
            f"Approve or reject."
        )

    yield RequestInput(
        message=message,
        payload=expense,
    )


def process_decision(node_input, ctx: Context) -> Event:  # type: ignore[no-untyped-def]
    """Process the human's approval decision and log the outcome."""
    # node_input is the response from RequestInput — the approval UI
    # sends {"decision": "approve"} or {"decision": "reject"}.
    decision = "unknown"
    if isinstance(node_input, dict):
        decision = node_input.get("decision", "unknown")
    elif isinstance(node_input, str):
        decision = "approve" if "approve" in node_input.lower() else "reject"

    approved = decision == "approve"
    expense = ctx.state.get("expense_data", {})
    status = "approved" if approved else "rejected"

    log_entry = {
        "severity": "INFO" if approved else "WARNING",
        "message": f"Expense {status} by manager",
        "decision": status,
    }
    print(json.dumps(log_entry), flush=True)

    submitter = expense.get("submitter", "unknown")
    amount = expense.get("amount", 0)
    category = expense.get("category", "")
    description = expense.get("description", "")
    date = expense.get("date", "")

    parts = [f"${amount:.2f} expense from {submitter} has been {status}."]
    if description:
        parts.append(f'"{description}" ({category}) on {date}.')
    if approved:
        parts.append(
            "The expense has been logged and will be processed for reimbursement."
        )
    else:
        parts.append(
            "The submitter will be notified and may resubmit with additional documentation."
        )

    return Event(output={"status": status, "message": " ".join(parts)})


# ---------------------------------------------------------------------------
# Graph-based workflow — the root agent
# ---------------------------------------------------------------------------

root_agent = Workflow(
    name="expense_processor",
    edges=[
        ("START", parse_expense_email, route_by_amount),
        (
            route_by_amount,
            {
                "AUTO_APPROVE": auto_approve,
                "NEEDS_REVIEW": security_checkpoint,
            },
        ),
        (
            security_checkpoint,
            {
                "CLEAN": review_agent,
                "FLAGGED_SECURITY": request_approval,
            },
        ),
        (review_agent, request_approval),
        (request_approval, process_decision),
    ],
)
