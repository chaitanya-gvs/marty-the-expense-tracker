from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.apis.schemas.common import ApiResponse
from src.apis.schemas.settlements import (
    PaymentHistoryEntry,
    SettlementDetail,
    SettlementEntry,
    SettlementFilters,
    SettlementSummary,
    SettlementTransaction,
)
from src.services.database_manager.connection import get_db_session
from src.services.grouping.rules import split_original_sql
from src.utils.logger import get_logger
from src.utils.settings import get_settings

logger = get_logger(__name__)

router = APIRouter(prefix="/settlements", tags=["settlements"])

# Tolerance for balance discrepancy between local calculation and Splitwise API (one cent)
BALANCE_DISCREPANCY_THRESHOLD = 0.01

_settings = get_settings()
CURRENT_USER_NAMES = {name.strip() for name in _settings.CURRENT_USER_NAMES.split(",")}


def _normalize_participant_name(name: str) -> str:
    """
    Normalize participant name to a canonical form (title case).
    This handles case variations like 'prachi rai' vs 'Prachi Rai'.
    """
    if not name:
        return name
    
    # Keep "me" as-is (special case)
    if name.lower() == "me":
        return "me"
    
    # Convert to title case (e.g., "prachi rai" -> "Prachi Rai")
    # Split by spaces and title-case each word
    parts = name.split()
    normalized = " ".join(word.capitalize() for word in parts)
    
    return normalized


def _is_current_user(name: str) -> bool:
    """Check if a participant name represents the current user."""
    if not name:
        return False
    return name.lower() in CURRENT_USER_NAMES


def _calculate_participant_share(split_breakdown: Dict[str, Any], participant: str, total_amount: float) -> float:
    """Calculate a participant's share from split breakdown."""
    if not split_breakdown or not isinstance(split_breakdown, dict):
        return 0.0
    
    mode = split_breakdown.get("mode", "equal")
    entries = split_breakdown.get("entries", [])
    
    if mode == "equal":
        # Equal split: total amount divided by number of participants
        if entries:
            return total_amount / len(entries)
        return 0.0
    elif mode == "custom":
        # Custom split: find the participant's specific amount
        normalized_participant = _normalize_participant_name(participant)
        is_looking_for_me = normalized_participant == "me"
        for entry in entries:
            entry_participant = entry.get("participant")
            if not entry_participant:
                continue
            if is_looking_for_me:
                # Match literal "me" OR any variant of the current user's name
                # (Splitwise-synced splits may store the user's real name instead of "me")
                if _normalize_participant_name(entry_participant) == "me" or _is_current_user(entry_participant):
                    return float(entry.get("amount", 0))
            else:
                if _normalize_participant_name(entry_participant) == normalized_participant:
                    return float(entry.get("amount", 0))
        return 0.0
    
    return 0.0


def _infer_paid_by(transaction: Dict[str, Any]) -> Optional[str]:
    """
    Infer who paid for a transaction when paid_by is None.

    Logic:
    1. Use the transaction DB paid_by column if set
    2. Use split_breakdown.paid_by if explicitly set (e.g. manually-split bank transactions
       where the user chose a participant as payer in the split editor)
    3. If account is not "Splitwise", it's likely from a bank statement, so "me" paid
    4. Otherwise, check split_breakdown entries to find who has the highest paid_share
    """
    paid_by = transaction.get("paid_by")
    if paid_by:
        return paid_by

    # Check split_breakdown.paid_by — this is set by the split editor when the user
    # explicitly marks a participant (not themselves) as the payer on a bank transaction.
    split_breakdown = transaction.get("split_breakdown", {})
    if split_breakdown and isinstance(split_breakdown, dict):
        sb_paid_by = split_breakdown.get("paid_by")
        if sb_paid_by:
            return sb_paid_by

    # If account is not Splitwise, it's from a bank statement, so I likely paid
    account = transaction.get("account", "")
    if account and account.lower() != "splitwise":
        return "me"
    
    # Otherwise, check split_breakdown to find who paid the most
    split_breakdown = transaction.get("split_breakdown", {})
    if not split_breakdown or not isinstance(split_breakdown, dict):
        return None
    
    entries = split_breakdown.get("entries", [])
    if not entries:
        return None
    
    # Find the entry with the highest paid_share
    max_paid_share = 0.0
    payer = None
    
    for entry in entries:
        paid_share = entry.get("paid_share", 0.0)
        if paid_share > max_paid_share:
            max_paid_share = paid_share
            payer = entry.get("participant")
    
    return payer if max_paid_share > 0 else None


def _is_refund_credit(transaction: Dict[str, Any]) -> bool:
    """
    A shared credit in a refund category is money back on a shared purchase, so
    it takes each share off the side the purchase added it to. Every other
    shared credit is someone paying the user back.
    """
    return transaction.get("direction") == "credit" and bool(transaction.get("is_refund"))


def _is_group_row_credit(transaction: Dict[str, Any]) -> bool:
    """A group whose total is money in is not someone paying the user back."""
    return (
        bool(transaction.get("is_grouped_expense"))
        and transaction.get("direction") == "credit"
        and not _is_refund_credit(transaction)
    )


def _get_participants_from_split_breakdown(split_breakdown: Dict[str, Any], normalize: bool = True) -> List[str]:
    """
    Extract all participants from split breakdown.
    
    Args:
        split_breakdown: The split breakdown dictionary
        normalize: If True, normalize names to canonical form and exclude current user
    """
    if not split_breakdown or not isinstance(split_breakdown, dict):
        return []
    
    entries = split_breakdown.get("entries", [])
    participants = []
    seen_normalized = set()
    
    for entry in entries:
        participant = entry.get("participant")
        if not participant:
            continue
        
        # Exclude current user variations
        if normalize and _is_current_user(participant):
            continue
        
        # Normalize name if requested
        if normalize:
            normalized = _normalize_participant_name(participant)
            if normalized not in seen_normalized:
                seen_normalized.add(normalized)
                participants.append(normalized)
        else:
            if participant not in participants:
                participants.append(participant)
    
    return participants


async def _get_settlement_transactions(
    db_session: AsyncSession,
    filters: SettlementFilters,
    participant: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Get transactions for settlement calculations."""
    
    # Build the base query. A split row is left out: its pieces carry the shares.
    query = f"""
        SELECT
            id, transaction_date,
            COALESCE(user_description, description) as description,
            amount, split_share_amount, is_grouped_expense,
            split_breakdown, paid_by, account, direction, transaction_type,
            raw_data->'group'->>'name' as group_name,
            COALESCE(
                (SELECT c.is_refund FROM categories c WHERE c.id = transactions.category_id), false
            ) as is_refund
        FROM transactions
        WHERE is_shared = true
        AND split_breakdown IS NOT NULL
        AND is_deleted = false
        AND NOT {split_original_sql('transactions')}
    """
    
    params = {}
    
    # Add date filters
    if filters.date_range_start:
        query += " AND transaction_date >= :date_start"
        params["date_start"] = filters.date_range_start
    
    if filters.date_range_end:
        query += " AND transaction_date <= :date_end"
        params["date_end"] = filters.date_range_end
    
    # Add amount filter
    if filters.min_amount is not None:
        query += " AND amount >= :min_amount"
        params["min_amount"] = filters.min_amount
    
    # Order by date
    query += " ORDER BY transaction_date DESC"
    
    result = await db_session.execute(text(query), params)
    transactions = result.fetchall()
    
    # Convert to list of dicts and filter by participant if specified
    filtered_transactions = []
    for row in transactions:
        transaction_dict = {
            "id": str(row.id),
            "date": row.transaction_date.isoformat(),
            "description": row.description,
            "amount": float(row.amount),
            "split_share_amount": float(row.split_share_amount) if row.split_share_amount else 0.0,
            "split_breakdown": row.split_breakdown if row.split_breakdown else {},
            "paid_by": row.paid_by,  # Who actually paid for this transaction
            "account": row.account,
            "direction": row.direction,
            "transaction_type": row.transaction_type,
            "group_name": row.group_name,
            "is_refund": row.is_refund,
            "is_grouped_expense": row.is_grouped_expense,
        }
        
        # Filter by participant if specified (use normalized comparison)
        if participant:
            participants = _get_participants_from_split_breakdown(transaction_dict["split_breakdown"], normalize=True)
            normalized_participant = _normalize_participant_name(participant)
            if normalized_participant not in participants:
                continue
        
        filtered_transactions.append(transaction_dict)
    
    return filtered_transactions


def _calculate_settlements(transactions: List[Dict[str, Any]]) -> SettlementSummary:
    """Calculate settlements from transaction data."""
    
    # Track balances per participant (using normalized names)
    participant_balances: Dict[str, Dict[str, float]] = {}
    
    for transaction in transactions:
        split_breakdown = transaction.get("split_breakdown", {})
        if not split_breakdown or _is_group_row_credit(transaction):
            continue
        
        total_amount = transaction["amount"]
        # Get normalized participants (excludes current user)
        participants = _get_participants_from_split_breakdown(split_breakdown, normalize=True)
        
        # Infer who paid if paid_by is None
        paid_by = _infer_paid_by(transaction)
        normalized_paid_by = _normalize_participant_name(paid_by) if paid_by else None
        
        for participant in participants:
            # participant is already normalized here
            if participant not in participant_balances:
                participant_balances[participant] = {
                    "amount_owed_to_me": 0.0,
                    "amount_i_owe": 0.0,
                    "transaction_count": 0,
                    "payment_count": 0,
                }

            # Calculate shares using original participant names from entries
            participant_share = _calculate_participant_share(split_breakdown, participant, total_amount)
            my_share = _calculate_participant_share(split_breakdown, "me", total_amount)

            # Handle settlement calculation based on who paid
            # Only include transactions where either I paid or the participant paid
            is_paid_by_me = normalized_paid_by == "me"
            is_paid_by_participant = normalized_paid_by == participant or (paid_by and paid_by == participant)

            # Check if this is a settlement payment (incoming credit — someone paid you back)
            is_refund = _is_refund_credit(transaction)
            is_payment_transaction = transaction.get("direction") == "credit" and not is_refund

            if is_payment_transaction:
                # Credit = participant paid me. Use direction as the authoritative signal.
                # paid_by defaults to "me" in the split editor for all transaction types,
                # so it cannot be trusted for credit transactions. A credit in my account
                # always means the participant sent money to me.
                payment_amount = transaction["amount"]
                participant_balances[participant]["amount_owed_to_me"] -= payment_amount
                participant_balances[participant]["payment_count"] += 1
            else:
                # Regular expense, or a refund undoing one
                if is_refund:
                    participant_share, my_share = -participant_share, -my_share

                if is_paid_by_me:
                    # I paid for the participant's share, so they owe me their share
                    participant_balances[participant]["amount_owed_to_me"] += participant_share
                    participant_balances[participant]["transaction_count"] += 1
                elif is_paid_by_participant:
                    # Participant paid for my share, so I owe them my share
                    participant_balances[participant]["amount_i_owe"] += my_share
                    participant_balances[participant]["transaction_count"] += 1
                # If paid_by is someone else, we don't track that in our settlements (skip transaction)
    
    # Convert to settlement entries
    settlements = []
    total_owed_to_me = 0.0
    total_i_owe = 0.0
    
    for participant, balance in participant_balances.items():
        # Exclude current user variations (should already be filtered, but double-check)
        if _is_current_user(participant):
            continue
        
        net_balance = balance["amount_owed_to_me"] - balance["amount_i_owe"]
        
        # Skip zero balances if not including settled
        if net_balance == 0.0:
            continue
        
        settlement_entry = SettlementEntry(
            participant=participant,
            amount_owed_to_me=balance["amount_owed_to_me"],
            amount_i_owe=balance["amount_i_owe"],
            net_balance=net_balance,
            transaction_count=balance["transaction_count"],
            payment_count=balance.get("payment_count", 0),
        )
        
        settlements.append(settlement_entry)
        total_owed_to_me += balance["amount_owed_to_me"]
        total_i_owe += balance["amount_i_owe"]
    
    # Sort by absolute net balance (highest first)
    settlements.sort(key=lambda x: abs(x.net_balance), reverse=True)
    
    return SettlementSummary(
        total_amount_owed_to_me=total_owed_to_me,
        total_amount_i_owe=total_i_owe,
        net_total_balance=total_owed_to_me - total_i_owe,
        participant_count=len(settlements),
        settlements=settlements
    )


@router.get("/summary", response_model=ApiResponse)
async def get_settlement_summary(
    date_range_start: Optional[date] = Query(None, description="Start date for filtering"),
    date_range_end: Optional[date] = Query(None, description="End date for filtering"),
    min_amount: Optional[float] = Query(None, description="Minimum transaction amount"),
    db_session: AsyncSession = Depends(get_db_session)
):
    """Get summary of all settlements."""
    logger.info("Fetching settlement summary")
    try:
        filters = SettlementFilters(
            date_range_start=date_range_start,
            date_range_end=date_range_end,
            min_amount=min_amount,
            include_settled=False
        )
        
        transactions = await _get_settlement_transactions(db_session, filters)
        settlement_summary = _calculate_settlements(transactions)

        # Fetch cached Splitwise balances from participants table
        splitwise_balances = await db_session.execute(
            text("""
                SELECT name, splitwise_balance, balance_synced_at
                FROM participants
                WHERE splitwise_balance IS NOT NULL
            """)
        )
        # Build a lookup: normalized_name -> (balance, synced_at)
        splitwise_balance_map = {}
        for row in splitwise_balances.fetchall():
            normalized = _normalize_participant_name(row.name).lower()
            synced_str = row.balance_synced_at.isoformat() if row.balance_synced_at else None
            splitwise_balance_map[normalized] = (float(row.splitwise_balance), synced_str)

        # Enrich each settlement entry with Splitwise balance data
        enriched_settlements = []
        for entry in settlement_summary.settlements:
            sw_data = splitwise_balance_map.get(entry.participant.lower())
            if sw_data:
                sw_balance, synced_at = sw_data
                has_discrepancy = abs(entry.net_balance - sw_balance) > BALANCE_DISCREPANCY_THRESHOLD
                enriched_entry = entry.model_copy(update={
                    "splitwise_balance": sw_balance,
                    "balance_synced_at": synced_at,
                    "has_discrepancy": has_discrepancy,
                })
                enriched_settlements.append(enriched_entry)
            else:
                enriched_settlements.append(entry)

        # Replace settlements list with enriched version
        settlement_summary = settlement_summary.model_copy(update={"settlements": enriched_settlements})

        logger.info("Returned settlement summary with %d participants", settlement_summary.participant_count)
        return ApiResponse(
            data=settlement_summary.model_dump(),
            message="Settlement summary retrieved successfully"
        )

    except Exception:
        logger.error("Failed to get settlement summary", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/participant/{participant}", response_model=ApiResponse)
async def get_participant_settlement(
    participant: str,
    date_range_start: Optional[date] = Query(None, description="Start date for filtering"),
    date_range_end: Optional[date] = Query(None, description="End date for filtering"),
    min_amount: Optional[float] = Query(None, description="Minimum transaction amount"),
    db_session: AsyncSession = Depends(get_db_session)
):
    """Get detailed settlement information for a specific participant."""
    logger.info("Fetching settlement detail for participant=%s", participant)
    try:
        filters = SettlementFilters(
            date_range_start=date_range_start,
            date_range_end=date_range_end,
            min_amount=min_amount,
            include_settled=True
        )
        
        transactions = await _get_settlement_transactions(db_session, filters, participant)

        # Calculate detailed settlement for this participant
        expense_transactions = []
        payment_history_entries = []
        total_shared_amount = 0.0
        amount_owed_to_me = 0.0
        amount_i_owe = 0.0

        for transaction in transactions:
            split_breakdown = transaction.get("split_breakdown", {})
            if not split_breakdown or _is_group_row_credit(transaction):
                continue

            total_amount = transaction["amount"]
            # Normalize participant name for comparison
            normalized_participant = _normalize_participant_name(participant)
            participant_share = _calculate_participant_share(split_breakdown, normalized_participant, total_amount)
            my_share = _calculate_participant_share(split_breakdown, "me", total_amount)

            # Infer who paid if paid_by is None
            paid_by = _infer_paid_by(transaction)
            normalized_paid_by = _normalize_participant_name(paid_by) if paid_by else None

            # Only include transactions where either I paid or the participant paid
            # This ensures we don't show duplicate transactions paid by someone else
            is_paid_by_me = normalized_paid_by == "me"
            is_paid_by_participant = normalized_paid_by == normalized_participant or (paid_by and paid_by == participant)

            # Check if this is a settlement payment (direction == "credit" for Splitwise payments)
            is_refund = _is_refund_credit(transaction)
            is_payment_transaction = transaction.get("direction") == "credit" and not is_refund

            if is_payment_transaction:
                # Credit = participant paid me. Use direction as the authoritative signal;
                # paid_by defaults to "me" in the UI for all transaction types so it cannot
                # be trusted here. A credit in my account always means the participant paid.
                payment_amount = transaction["amount"]
                payment_history_entries.append(PaymentHistoryEntry(
                    id=transaction["id"],
                    date=transaction["date"],
                    amount=payment_amount,
                    description=transaction.get("description", "Settlement"),
                    paid_by=participant
                ))
                amount_owed_to_me -= payment_amount
                continue

            # Skip transactions where neither I nor the participant paid
            if not (is_paid_by_me or is_paid_by_participant):
                continue

            # Only include if there's a meaningful share for either party
            if participant_share > 0 or my_share > 0:
                if is_refund:
                    participant_share, my_share = -participant_share, -my_share

                settlement_transaction = SettlementTransaction(
                    id=transaction["id"],
                    date=transaction["date"],
                    description=transaction["description"],
                    amount=total_amount,
                    my_share=my_share,
                    participant_share=participant_share,
                    paid_by=paid_by or "Unknown",  # Show inferred payer or "Unknown" if still can't determine
                    split_breakdown=split_breakdown,
                    group_name=transaction.get("group_name"),
                )

                expense_transactions.append(settlement_transaction)
                # Only add the relevant shares to total, not the full amount
                if is_paid_by_me:
                    # I paid for the participant's share
                    total_shared_amount += participant_share
                elif is_paid_by_participant:
                    # Participant paid for my share
                    total_shared_amount += my_share

                if is_paid_by_me:
                    # I paid for the participant's share, so they owe me their share
                    amount_owed_to_me += participant_share
                elif is_paid_by_participant:
                    # Participant paid for my share, so I owe them my share
                    amount_i_owe += my_share

        net_balance = amount_owed_to_me - amount_i_owe

        # Fetch Splitwise balance for this participant from the participants table
        sw_result = await db_session.execute(
            text("""
                SELECT splitwise_balance, balance_synced_at
                FROM participants
                WHERE LOWER(name) = LOWER(:name)
                LIMIT 1
            """),
            {"name": _normalize_participant_name(participant)},
        )
        sw_row = sw_result.fetchone()
        sw_balance: Optional[float] = None
        synced_at_str: Optional[str] = None
        has_discrepancy: bool = False
        if sw_row and sw_row.splitwise_balance is not None:
            sw_balance = float(sw_row.splitwise_balance)
            synced_at_str = sw_row.balance_synced_at.isoformat() if sw_row.balance_synced_at else None
            has_discrepancy = abs(net_balance - sw_balance) > BALANCE_DISCREPANCY_THRESHOLD

        settlement_detail = SettlementDetail(
            participant=participant,
            net_balance=net_balance,
            transactions=expense_transactions,
            total_shared_amount=total_shared_amount,
            payment_history=payment_history_entries,
            splitwise_balance=sw_balance,
            balance_synced_at=synced_at_str,
            has_discrepancy=has_discrepancy,
        )
        
        logger.info("Returned settlement detail for participant=%s, net_balance=%.2f", participant, net_balance)
        return ApiResponse(
            data=settlement_detail.model_dump(),
            message=f"Settlement details for {participant} retrieved successfully"
        )

    except Exception:
        logger.error("Failed to get settlement detail for participant=%s", participant, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/participants", response_model=ApiResponse)
async def get_all_participants(
    date_range_start: Optional[date] = Query(None, description="Start date for filtering"),
    date_range_end: Optional[date] = Query(None, description="End date for filtering"),
    db_session: AsyncSession = Depends(get_db_session)
):
    """Get list of all participants with shared transactions."""
    logger.info("Fetching settlement participants list")
    try:
        filters = SettlementFilters(
            date_range_start=date_range_start,
            date_range_end=date_range_end,
            include_settled=True
        )
        
        transactions = await _get_settlement_transactions(db_session, filters)
        
        # Collect all unique participants (normalized)
        all_participants = set()
        for transaction in transactions:
            split_breakdown = transaction.get("split_breakdown", {})
            # Get normalized participants (excludes current user automatically)
            participants = _get_participants_from_split_breakdown(split_breakdown, normalize=True)
            all_participants.update(participants)
        
        # Additional check to exclude current user variations (should already be filtered)
        all_participants = {p for p in all_participants if not _is_current_user(p)}
        
        participants_list = sorted(list(all_participants))
        
        logger.info("Returned %d settlement participants", len(participants_list))
        return ApiResponse(
            data={"participants": participants_list},
            message="Participants list retrieved successfully"
        )

    except Exception:
        logger.error("Failed to get settlement participants list", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
