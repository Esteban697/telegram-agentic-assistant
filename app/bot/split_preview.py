"""Render the SplitTogether draft preview in Spanish (catalogue only).

The figures come from the API's own preview — this module formats them, it never computes a
share. The approval button and this text therefore cannot disagree: both read
``draft.preview``.
"""

from __future__ import annotations

from app.bot import messages
from app.integrations.splittogether import AgentContext, CreatedExpense, ExpenseDraft
from app.services.split_intent import ResolvedDraft

_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}


def format_minor(minor: int, currency: str) -> str:
    sign = "-" if minor < 0 else ""
    units, cents = divmod(abs(int(minor)), 100)
    symbol = _SYMBOLS.get(currency.upper())
    return (
        f"{sign}{units},{cents:02d} {symbol}"
        if symbol
        else f"{sign}{units},{cents:02d} {currency.upper()}"
    )


def _names(context: AgentContext) -> dict[str, str]:
    return {member.id: member.name for group in context.groups for member in group.members}


def render_preview(
    draft: ExpenseDraft, context: AgentContext, resolved: ResolvedDraft
) -> str:
    preview = draft.preview
    currency = preview.expense.currency
    names = _names(context)
    method = resolved.display.get("method", "equal")
    count = len(preview.allocations) or len(resolved.display.get("participants", []))

    lines = [
        messages.render("split.preview.title"),
        messages.render(
            "split.preview.head",
            description=preview.expense.description,
            amount=format_minor(preview.expense.amount_minor, currency),
        ),
        messages.render(
            "split.preview.meta",
            group=resolved.group_name,
            date=preview.expense.expense_date.isoformat(),
            payer=resolved.display.get("payer_name", ""),
        ),
    ]

    if method == "equal":
        lines.append(messages.render("split.preview.method_equal", count=count))
    elif method == "exact":
        lines.append(messages.render("split.preview.method_exact"))
    elif method == "percentage":
        lines.append(messages.render("split.preview.method_percentage"))
    else:
        lines.append(messages.render("split.preview.method_weighted"))

    for allocation in preview.allocations:
        lines.append(
            messages.render(
                "split.preview.share",
                name=names.get(allocation.user_id, allocation.user_id),
                amount=format_minor(allocation.amount_minor, currency),
            )
        )

    if preview.validation.remaining_minor == 0:
        lines.append(
            messages.render(
                "split.preview.totals_ok",
                amount=format_minor(preview.validation.total_shares_minor, currency),
            )
        )
    else:
        lines.append(
            messages.render(
                "split.preview.totals_bad",
                total=format_minor(preview.validation.total_shares_minor, currency),
                amount=format_minor(preview.expense.amount_minor, currency),
            )
        )

    if draft.duplicate_candidates:
        candidate = draft.duplicate_candidates[0]
        lines.append(
            messages.render(
                "split.preview.duplicate",
                description=candidate.description,
                amount=format_minor(candidate.amount_minor, candidate.currency),
                date=candidate.expense_date.isoformat(),
            )
        )

    warnings = (resolved.payload.get("receipt_extraction") or {}).get("warnings") or []
    if "low_confidence" in warnings or "line_items_do_not_match_total" in warnings:
        lines.append(messages.render("split.preview.low_confidence"))

    ttl_minutes = max(
        0, int((draft.expires_at - draft.created_at).total_seconds() // 60)
    )
    lines.append(messages.render("split.preview.expires", minutes=ttl_minutes))
    return "\n".join(lines)


def render_created(expense: CreatedExpense, *, group_name: str) -> str:
    return messages.render(
        "split.created",
        group=group_name,
        description=expense.description,
        amount=format_minor(expense.amount_minor, expense.currency),
    )


__all__ = ["format_minor", "render_created", "render_preview"]
