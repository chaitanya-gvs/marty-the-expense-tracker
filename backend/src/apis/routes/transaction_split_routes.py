"""
Routes for split/group/transfer operations on transactions.
"""

from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, HTTPException
from sqlalchemy import func, insert, text, update

from src.apis.schemas.common import ApiResponse
from src.apis.schemas.transactions import (
    GroupExpenseRequest,
    GroupTransferRequest,
    SplitTransactionRequest,
    UngroupExpenseRequest,
    UngroupSplitRequest,
)
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.transaction import Transaction
from src.services.database_manager.operations import CategoryOperations, TransactionOperations
from src.services.grouping.rules import (
    GROUP_A_PART_INSTEAD,
    group_net,
    is_split_original,
    split_refusal,
)
from src.services.grouping.totals import recalculate_groups
from src.utils.db_utils import handle_database_operation
from src.utils.logger import get_logger
from src.utils.transaction_utils import _convert_db_transaction_to_response

logger = get_logger(__name__)
router = APIRouter(prefix="/transactions", tags=["transactions"])

async def _write_split(source_id: str, parts: list[dict], split_id: str, delete_source: bool) -> list[str]:
    """
    Add the parts and move the source row into the split (or delete it) in one
    database transaction, so a failure changes nothing. Returns the new ids.
    """
    async with get_session_factory()() as session, session.begin():
        part_ids = []
        for part in parts:
            result = await session.execute(
                # clock_timestamp, not the transaction's start time, keeps the parts in the order given
                insert(Transaction)
                .values(**part, split_id=split_id, created_at=func.clock_timestamp())
                .returning(Transaction.id)
            )
            part_ids.append(str(result.scalar_one()))

        changes = {"split_id": split_id, "updated_at": func.now()}
        if delete_source:
            changes |= {"is_deleted": True, "deleted_at": func.now()}
        result = await session.execute(
            update(Transaction).where(Transaction.id == source_id).values(**changes).returning(Transaction.group_id)
        )
        source_group = result.scalar_one_or_none()

    # Splitting a grouped row is refused, so this acts only if it was grouped meanwhile
    await recalculate_groups([source_group])
    return part_ids


@router.post("/group-transfer", response_model=ApiResponse)
async def group_transfer(request: GroupTransferRequest):
    """Group transactions as a transfer."""
    logger.info("Grouping %d transactions as transfer", len(request.transaction_ids))
    try:
        # Generate a transfer group ID
        group_id = str(uuid4())

        for transaction_id in request.transaction_ids:
            transaction = await TransactionOperations.get_transaction_by_id(transaction_id)
            if transaction and transaction.get('is_grouped_expense'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Transaction {transaction_id} is the summary row of a grouped expense. Ungroup first or select only the individual transactions.",
                )
            if transaction and await is_split_original(transaction):
                raise HTTPException(status_code=400, detail=GROUP_A_PART_INSTEAD)

        # Update all transactions to have the same transfer group ID
        updated_transactions = []
        for transaction_id in request.transaction_ids:
            success = await TransactionOperations.update_transaction(
                transaction_id,
                group_id=group_id,
            )
            if success:
                transaction = await TransactionOperations.get_transaction_by_id(transaction_id)
                updated_transactions.append(_convert_db_transaction_to_response(transaction))

        logger.info("Grouped transfer, group_id=%s", group_id)
        return ApiResponse(data=updated_transactions, message="Transfer grouped successfully")

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to group transfer, group_id=%s", group_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/group-expense", response_model=ApiResponse)
async def group_expense(request: GroupExpenseRequest):
    """
    Group multiple transactions into a single collapsed expense.

    Creates a new collapsed transaction with:
    - Net amount calculated from all grouped transactions (credits - debits)
    - All individual transactions linked via group_id
    - Individual transactions hidden from main view
    - Collapsed transaction can be shared/split like any other transaction
    """
    logger.info("Grouping %d transactions as expense", len(request.transaction_ids))
    try:
        group_id = str(uuid4())

        # Validate all transactions exist
        transactions = []
        for transaction_id in request.transaction_ids:
            transaction = await handle_database_operation(
                TransactionOperations.get_transaction_by_id,
                transaction_id,
            )
            if not transaction:
                raise HTTPException(status_code=404, detail=f"Transaction {transaction_id} not found")

            # Reject only if this row is the collapsed summary of a grouped expense (cannot group that with others)
            if transaction.get('group_id') and transaction.get('is_grouped_expense'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Transaction {transaction_id} is the summary row of a grouped expense. Ungroup first or select only the individual transactions.",
                )
            if await is_split_original(transaction):
                raise HTTPException(status_code=400, detail=GROUP_A_PART_INSTEAD)
            # Individuals in a group (or orphaned group) are allowed: we will assign them to the new group
            transactions.append(transaction)

        if not transactions:
            raise HTTPException(status_code=400, detail="No valid transactions to group")

        amount_abs, direction = group_net(transactions)
        net_amount = -amount_abs if direction == "debit" else amount_abs
        earliest_date = min(
            (t['transaction_date'] for t in transactions if t.get('transaction_date')), default=None
        )

        # Update all individual transactions with the group ID
        updated_transactions = []
        for transaction in transactions:
            success = await handle_database_operation(
                TransactionOperations.update_transaction,
                str(transaction.get('id')),
                group_id=group_id,
            )
            if success:
                updated_tx = await handle_database_operation(
                    TransactionOperations.get_transaction_by_id,
                    str(transaction.get('id')),
                )
                updated_transactions.append(_convert_db_transaction_to_response(updated_tx))

        # Determine category
        category = request.category if request.category else transactions[0].get('category')

        # Determine account (use first transaction's account)
        account = transactions[0].get('account', '')

        # Create the collapsed transaction
        collapsed_transaction_id = await handle_database_operation(
            TransactionOperations.create_transaction,
            transaction_date=earliest_date,
            amount=amount_abs,
            direction=direction,
            transaction_type="purchase",  # Use valid transaction type; is_grouped_expense=True marks it as grouped
            account=account,
            category=category,
            description=request.description,
            transaction_time=None,
            split_share_amount=None,
            is_shared=False,
            is_split=False,
            split_breakdown=None,
            sub_category=None,
            tags=[],
            notes=f"Grouped expense containing {len(transactions)} transactions",
            reference_number=None,
            related_mails=[],
            source_file=None,
            raw_data=None,
            group_id=group_id,
            is_grouped_expense=True,
            transaction_source="manual_entry",
        )

        # Fetch the created collapsed transaction
        collapsed_transaction = await handle_database_operation(
            TransactionOperations.get_transaction_by_id,
            collapsed_transaction_id,
        )

        logger.info("Grouped %d transactions, group_id=%s", len(transactions), group_id)
        return ApiResponse(
            data={
                "collapsed_transaction": _convert_db_transaction_to_response(collapsed_transaction),
                "grouped_transactions": updated_transactions,
                "net_amount": float(net_amount),
                "group_id": group_id,
            },
            message=f"Successfully grouped {len(transactions)} transactions into a single expense",
        )

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to group expense, group_id=%s", group_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/ungroup-expense", response_model=ApiResponse)
async def ungroup_expense(request: UngroupExpenseRequest):
    """
    Ungroup expense transactions.

    - Deletes the collapsed transaction (where is_grouped_expense = True)
    - Removes group_id from all individual transactions
    - Individual transactions become visible again in the main view
    """
    logger.info("Ungrouping expense, group_id=%s", request.group_id)
    try:
        async with get_session_factory()() as session:
            # Get all transactions in the group
            result = await session.execute(
                text("""
                    SELECT id, is_grouped_expense
                    FROM transactions
                    WHERE group_id = :group_id
                    AND is_deleted = false
                """),
                {"group_id": request.group_id},
            )
            transactions = result.fetchall()

            if not transactions:
                # Make this idempotent: if already ungrouped (or never existed), don't error.
                return ApiResponse(
                    data={"restored_transactions": [], "deleted_collapsed": False},
                    message="Grouped expense already ungrouped",
                )

            # Old data can hold more than one group row per group, so all of them go
            collapsed_transaction_ids = [str(t.id) for t in transactions if t.is_grouped_expense]
            individual_transaction_ids = [str(t.id) for t in transactions if not t.is_grouped_expense]

            for collapsed_transaction_id in collapsed_transaction_ids:
                await handle_database_operation(
                    TransactionOperations.delete_transaction,
                    collapsed_transaction_id,
                )

            # Remove group_id from all individual transactions
            restored_transactions = []
            for transaction_id in individual_transaction_ids:
                success = await handle_database_operation(
                    TransactionOperations.update_transaction,
                    transaction_id,
                    group_id=None,
                )
                if success:
                    restored = await handle_database_operation(
                        TransactionOperations.get_transaction_by_id,
                        transaction_id,
                    )
                    if restored is not None:
                        restored_transactions.append(_convert_db_transaction_to_response(restored))

            logger.info("Ungrouped expense, group_id=%s", request.group_id)
            return ApiResponse(
                data={
                    "restored_transactions": restored_transactions,
                    "deleted_collapsed": bool(collapsed_transaction_ids),
                },
                message=f"Ungrouped expense. {len(restored_transactions)} transactions restored.",
            )

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to ungroup expense, group_id=%s", request.group_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/ungroup-split", response_model=ApiResponse)
async def ungroup_split_transactions(request: UngroupSplitRequest):
    """
    Remove a split: delete its pieces and bring the original back, in one database
    transaction.

    The original is the live row of the split that is not a piece, or else the
    soft-deleted one (the split was made without keeping it). With neither, the
    pieces are all that is left of the amount, so the split cannot be removed.
    """
    logger.info("Ungrouping split, split_id=%s", request.split_id)
    try:
        async with get_session_factory()() as session, session.begin():
            result = await session.execute(
                text("""
                    SELECT id, COALESCE(NULLIF(user_description, ''), description) AS description,
                           is_split, is_deleted, group_id
                    FROM transactions
                    WHERE split_id = :split_id
                    ORDER BY is_deleted, deleted_at DESC, created_at
                """),
                {"split_id": request.split_id},
            )
            rows = result.fetchall()
            live = [row for row in rows if not row.is_deleted]

            if not live:
                raise HTTPException(status_code=404, detail="Split group not found")

            split_parts = [row for row in live if row.is_split]
            grouped_part = next((part for part in split_parts if part.group_id), None)
            if grouped_part:
                raise HTTPException(
                    status_code=400,
                    detail=f'Ungroup "{grouped_part.description}" before removing the split',
                )

            # Live rows sort first, then the most recently deleted
            original = next((row for row in rows if not row.is_split), None)
            if not original:
                raise HTTPException(
                    status_code=400,
                    detail="The original was not kept, so this split cannot be removed",
                )

            if split_parts:
                await session.execute(
                    update(Transaction)
                    .where(Transaction.id.in_([part.id for part in split_parts]))
                    .values(is_deleted=True, deleted_at=func.now(), updated_at=func.now())
                )
            await session.execute(
                update(Transaction)
                .where(Transaction.id == original.id)
                .values(split_id=None, is_deleted=False, deleted_at=None, updated_at=func.now())
            )

        # A grouped piece is refused above, so only the returning original can change a total
        await recalculate_groups([original.group_id])

        restored = await handle_database_operation(
            TransactionOperations.get_transaction_by_id,
            str(original.id),
        )
        logger.info("Ungrouped split, split_id=%s", request.split_id)
        return ApiResponse(
            data=_convert_db_transaction_to_response(restored),
            message="Split removed. "
            + ("Deleted original restored." if original.is_deleted else "Original transaction restored."),
        )

    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to ungroup split, split_id=%s", request.split_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/split-transaction", response_model=ApiResponse)
async def split_transaction(request: SplitTransactionRequest):
    """Split a transaction into multiple parts."""
    logger.info("Splitting transaction id=%s into %d parts", request.transaction_id, len(request.parts))
    try:
        # Generate the split ID early so it's available for error logging
        split_group_id = str(uuid4())

        # Get the original transaction
        original_transaction = await handle_database_operation(
            TransactionOperations.get_transaction_by_id,
            request.transaction_id,
        )

        if not original_transaction:
            raise HTTPException(status_code=404, detail="Transaction not found")

        refusal = split_refusal(original_transaction)
        if refusal:
            raise HTTPException(status_code=400, detail=refusal)
        if await is_split_original(original_transaction):
            raise HTTPException(status_code=400, detail="This is already split")

        # A piece that is split again is replaced by the new pieces, in the same split
        is_piece = bool(original_transaction.get('is_split'))
        if is_piece and original_transaction.get('split_id'):
            split_group_id = str(original_transaction['split_id'])

        total_parts_amount = sum(part.amount for part in request.parts)
        expected_amount = abs(float(original_transaction.get('amount', 0)))

        if abs(float(total_parts_amount) - expected_amount) > 0.01:  # Allow small floating point differences
            raise HTTPException(
                status_code=400,
                detail=f"Sum of split parts ({total_parts_amount}) does not equal expected amount ({expected_amount})",
            )

        category_ids = {}
        for name in {part.category or original_transaction.get('category') for part in request.parts}:
            category = await CategoryOperations.get_category_by_name(name) if name else None
            category_ids[name] = category['id'] if category else None

        parts = [
            {
                "transaction_date": original_transaction.get('transaction_date'),
                "transaction_time": original_transaction.get('transaction_time'),
                "amount": part.amount,
                "direction": original_transaction.get('direction'),
                "transaction_type": original_transaction.get('transaction_type', 'purchase'),
                "account": original_transaction.get('account'),
                "category_id": category_ids[part.category or original_transaction.get('category')],
                "sub_category": part.subcategory or original_transaction.get('sub_category'),
                "description": part.description,
                "tags": part.tags,
                "notes": part.notes,
                "reference_number": original_transaction.get('reference_number'),
                "related_mails": original_transaction.get('related_mails', []),
                "source_file": original_transaction.get('source_file'),
                # raw_data is not copied to pieces, to avoid serialization issues
                "is_split": True,
                "transaction_source": "manual_entry",
            }
            for part in request.parts
        ]

        # A re-split piece is deleted: left alive it would stay counted next to its new pieces.
        # Any other source records its split even when deleted; is_split stays false, it is not a piece.
        part_ids = await handle_database_operation(
            _write_split,
            request.transaction_id,
            parts,
            split_group_id,
            is_piece or request.delete_original,
        )

        listed_ids = part_ids if is_piece or request.delete_original else [request.transaction_id, *part_ids]
        created_transactions = []
        for transaction_id in listed_ids:
            transaction = await handle_database_operation(
                TransactionOperations.get_transaction_by_id,
                transaction_id,
            )
            created_transactions.append(_convert_db_transaction_to_response(transaction))

        logger.info(
            "Split transaction into %d parts, split_id=%s",
            len(created_transactions),
            split_group_id,
        )
        return ApiResponse(
            data={
                "split_group_id": split_group_id,
                "transactions": created_transactions,
            },
            message=f"Transaction split successfully into {len(created_transactions)} parts",
        )

    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Failed to split transaction, split_id=%s",
            split_group_id,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Internal server error")
