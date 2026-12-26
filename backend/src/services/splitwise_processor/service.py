"""
Splitwise service for processing and filtering transactions.
"""

from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any, Tuple

from src.utils.logger import get_logger
from src.services.splitwise_processor.schemas import (
    SplitwiseExpense, 
    ProcessedSplitwiseTransaction, 
    SplitwiseTransactionFilter
)
from .client import SplitwiseAPIClient

logger = get_logger(__name__)


class SplitwiseService:
    """Service for processing Splitwise transactions."""
    
    def __init__(self):
        """Initialize the Splitwise service."""
        self.client = SplitwiseAPIClient()
        self._current_user = None
    
    def get_current_user(self):
        """Get current user information."""
        if not self._current_user:
            self._current_user = self.client.get_current_user()
        return self._current_user

    def get_friends_with_balances(self):
        """Get all friends with their current net balances."""
        return self.client.get_friends_with_balances()
    
    def get_transactions_for_past_month(
        self, 
        exclude_created_by_me: bool = False,
        include_only_my_transactions: bool = True,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None
    ) -> Tuple[List[ProcessedSplitwiseTransaction], List[int]]:
        """
        Get transactions from the past month where the user is involved.
        
        Args:
            exclude_created_by_me: If True, additionally exclude transactions created by the
                current user. Defaults to False: who *created* an expense says nothing about
                who paid. Whether to ingest is decided by payer in _process_transaction
                (expenses the user paid are skipped; expenses others paid are ingested).
            include_only_my_transactions: If True, only include transactions where the user is involved
        
        Returns:
            (processed transactions, deleted_expense_ids) — Splitwise expense ids with deleted_at
            for local soft-delete; no filters applied to deleted ids.
        """
        # Use provided date range or calculate default past month
        if start_date is None or end_date is None:
            end_date = datetime.now()
            start_date = end_date - timedelta(days=30)
        
        logger.info(f"Fetching Splitwise transactions from {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}")
        
        # Get current user
        current_user = self.get_current_user()
        logger.info(f"Current user: {current_user.first_name} {current_user.last_name} (ID: {current_user.id})")
        
        # Fetch all expenses from the past month
        expenses = self.client.get_expenses(start_date=start_date, end_date=end_date)
        
        # Filter and process expenses
        processed_transactions = []
        deleted_expense_ids: List[int] = []
        
        for expense in expenses:
            if expense.deleted_at:
                deleted_expense_ids.append(expense.id)
                continue
            
            # Check if current user is involved in this expense
            user_involved = self._is_user_involved(expense, current_user.id)
            if include_only_my_transactions and not user_involved:
                continue
            
            # Check if we should exclude transactions created by current user
            if exclude_created_by_me and expense.created_by and expense.created_by.id == current_user.id:
                continue
            
            # Process the transaction
            processed_transaction = self._process_transaction(expense, current_user)
            if processed_transaction:
                processed_transactions.append(processed_transaction)
        
        logger.info(
            f"Processed {len(processed_transactions)} transactions for user {current_user.first_name}; "
            f"{len(deleted_expense_ids)} deleted in Splitwise"
        )
        return processed_transactions, deleted_expense_ids

    def get_transactions_updated_since(
        self,
        updated_after: datetime,
        updated_before: Optional[datetime] = None,
        exclude_created_by_me: bool = False,
        include_only_my_transactions: bool = True,
    ) -> Tuple[List[ProcessedSplitwiseTransaction], List[int], Optional[datetime]]:
        """
        Fetch only expenses updated after/before the given timestamps (incremental sync).
        Uses updated_after/updated_before API params; no date range.
        Returns (transactions, deleted_expense_ids, max_updated_at) where max_updated_at is for logging.
        """
        current_user = self.get_current_user()
        logger.info(
            f"Fetching Splitwise transactions updated after {updated_after.isoformat()}"
            + (f" and before {updated_before.isoformat()}" if updated_before else "")
        )

        expenses = self.client.get_expenses(
            updated_after=updated_after,
            updated_before=updated_before,
        )

        processed_transactions = []
        deleted_expense_ids: List[int] = []
        max_updated_at: Optional[datetime] = None

        for expense in expenses:
            if expense.deleted_at:
                deleted_expense_ids.append(expense.id)
                continue
            if include_only_my_transactions and not self._is_user_involved(expense, current_user.id):
                continue
            if exclude_created_by_me and expense.created_by and expense.created_by.id == current_user.id:
                continue

            processed = self._process_transaction(expense, current_user)
            if processed:
                processed_transactions.append(processed)
                if processed.updated_at and (max_updated_at is None or processed.updated_at > max_updated_at):
                    max_updated_at = processed.updated_at

        logger.info(
            f"Found {len(processed_transactions)} transactions updated since {updated_after.isoformat()}; "
            f"{len(deleted_expense_ids)} deleted in Splitwise"
        )
        return processed_transactions, deleted_expense_ids, max_updated_at

    def _is_user_involved(self, expense: SplitwiseExpense, user_id: int) -> bool:
        """Check if a user is involved in an expense."""
        for expense_user in expense.users:
            if expense_user.user.id == user_id:
                return True
        return False
    
    def _process_transaction(self, expense: SplitwiseExpense, current_user) -> Optional[ProcessedSplitwiseTransaction]:
        """Process a Splitwise expense into our transaction format."""
        try:
            # Settlement payments (someone paying someone back) are never ingested: the money
            # movement is already in the bank/UPI statement, so importing the Splitwise side
            # only creates a duplicate the user would have to delete by hand.
            if expense.payment is True:
                logger.debug(f"Skipping Splitwise expense {expense.id}: settlement payment")
                return None

            # Find current user's involvement in this expense
            my_share = 0.0
            participants = []
            paid_by = None
            max_paid_amount = 0.0
            
            # Create detailed split breakdown structure
            split_breakdown = {
                "mode": "custom",  # Splitwise always has custom amounts
                "entries": [],
                "include_me": True,
                "paid_by": None,
                "total_participants": len(expense.users)
            }
            
            for expense_user in expense.users:
                first_name = expense_user.user.first_name or ""
                last_name = expense_user.user.last_name or ""
                user_name = f"{first_name} {last_name}".strip()
                
                # Check if this is the current user
                is_current_user = expense_user.user.id == current_user.id
                
                # For the current user, use "me" in split_breakdown, but keep full name in participants list
                participant_name = "me" if is_current_user else user_name
                
                participants.append(user_name)
                
                if is_current_user:
                    my_share = expense_user.owed_share
                
                # Track who paid the most (primary payer)
                if expense_user.paid_share > max_paid_amount:
                    max_paid_amount = expense_user.paid_share
                    # Use "me" if current user paid, otherwise use their name
                    paid_by = "me" if is_current_user else user_name
                
                # Add to split breakdown entries
                split_breakdown["entries"].append({
                    "participant": participant_name,
                    "amount": float(expense_user.owed_share),
                    "paid_share": float(expense_user.paid_share),
                    "net_balance": float(expense_user.net_balance) if expense_user.net_balance else 0.0
                })
            
            # Set paid_by in split breakdown
            split_breakdown["paid_by"] = paid_by
            
            # Skip if user has no share (shouldn't happen due to filtering, but safety check)
            if my_share == 0.0:
                return None

            # Ingest by PAYER, never by creator. If the user is the primary payer the money
            # left their own bank/card/cash, so it is already in their statements and
            # importing it would double-count. Expenses someone else paid for exist in no
            # statement, so those are what Splitwise ingestion is for - whoever created them.
            if paid_by == "me":
                logger.debug(f"Skipping Splitwise expense {expense.id}: paid by current user (in statements)")
                return None
            
            # Determine if this is a payment transaction
            is_payment = expense.payment is True
            
            # Get category name
            category_name = expense.category.name if expense.category else "Uncategorized"
            
            # Get group name
            group_name = expense.group.name if expense.group else "Non-group"
            
            # Get creator name
            created_by_name = None
            if expense.created_by:
                created_by_name = f"{expense.created_by.first_name} {expense.created_by.last_name}".strip()
            
            # Build raw_data including updated_at for future cursor use (store Splitwise's timestamp)
            raw_data = {**expense.dict(), "split_breakdown": split_breakdown}
            if expense.updated_at is not None:
                raw_data["updated_at"] = expense.updated_at.isoformat()

            # Create processed transaction with enhanced data
            processed_transaction = ProcessedSplitwiseTransaction(
                splitwise_id=expense.id,
                description=expense.description,
                amount=expense.cost,
                currency=expense.currency_code,
                date=expense.date,
                category=category_name,
                group_name=group_name,
                source="splitwise",
                created_by=created_by_name,
                my_share=my_share,
                total_participants=len(participants),
                participants=participants,
                paid_by=paid_by,  # Who actually paid for this transaction
                is_payment=is_payment,
                updated_at=expense.updated_at,
                raw_data=raw_data,
            )
            
            return processed_transaction
            
        except Exception as e:
            logger.error(f"Failed to process transaction {expense.id}", exc_info=True)
            return None
    
    def get_transactions_with_filter(
        self, filter_criteria: SplitwiseTransactionFilter
    ) -> Tuple[List[ProcessedSplitwiseTransaction], List[int]]:
        """
        Get transactions with custom filter criteria.
        
        Args:
            filter_criteria: Filter criteria for transactions
        
        Returns:
            (processed transactions, deleted_expense_ids) — Splitwise expense ids with deleted_at
        """
        # Get current user
        current_user = self.get_current_user()
        
        # Fetch expenses with date range
        expenses = self.client.get_expenses(
            start_date=filter_criteria.start_date,
            end_date=filter_criteria.end_date
        )
        
        processed_transactions = []
        deleted_expense_ids: List[int] = []
        
        for expense in expenses:
            if expense.deleted_at:
                deleted_expense_ids.append(expense.id)
                continue
            
            # Apply filters
            if not self._matches_filter(expense, filter_criteria, current_user):
                continue
            
            # Process the transaction
            processed_transaction = self._process_transaction(expense, current_user)
            if processed_transaction:
                processed_transactions.append(processed_transaction)
        
        logger.info(
            f"Found {len(processed_transactions)} transactions matching filter criteria; "
            f"{len(deleted_expense_ids)} deleted in Splitwise"
        )
        return processed_transactions, deleted_expense_ids
    
    def _matches_filter(self, expense: SplitwiseExpense, filter_criteria: SplitwiseTransactionFilter, current_user) -> bool:
        """Check if an expense matches the filter criteria."""
        # Check if user is involved (if required)
        if filter_criteria.include_only_my_transactions:
            if not self._is_user_involved(expense, current_user.id):
                return False
        
        # Check if we should exclude transactions created by current user
        if filter_criteria.exclude_created_by_me and expense.created_by and expense.created_by.id == current_user.id:
            return False
        
        # Check amount filters
        if filter_criteria.min_amount is not None and expense.cost < filter_criteria.min_amount:
            return False
        
        if filter_criteria.max_amount is not None and expense.cost > filter_criteria.max_amount:
            return False
        
        # Check category filter
        if filter_criteria.categories:
            category_name = expense.category.name if expense.category else "Uncategorized"
            if category_name not in filter_criteria.categories:
                return False
        
        # Check group filter
        if filter_criteria.groups:
            group_name = expense.group.name if expense.group else "Non-group"
            if group_name not in filter_criteria.groups:
                return False
        
        return True
    
    def get_transaction_summary(self, transactions: List[ProcessedSplitwiseTransaction]) -> Dict[str, Any]:
        """Get a summary of processed transactions."""
        if not transactions:
            return {
                "total_transactions": 0,
                "total_amount": 0.0,
                "total_my_share": 0.0,
                "categories": {},
                "groups": {},
                "participants": {},
                "created_by": {}
            }
        
        total_amount = sum(t.amount for t in transactions)
        total_my_share = sum(t.my_share for t in transactions)
        
        # Category breakdown
        categories = {}
        for t in transactions:
            categories[t.category] = categories.get(t.category, 0) + t.my_share
        
        # Group breakdown
        groups = {}
        for t in transactions:
            group_name = t.group_name or "Non-group"
            groups[group_name] = groups.get(group_name, 0) + t.my_share
        
        # Participant breakdown
        participants = {}
        for t in transactions:
            for participant in t.participants:
                participants[participant] = participants.get(participant, 0) + 1
        
        # Created by breakdown
        created_by = {}
        for t in transactions:
            creator = t.created_by or "Unknown"
            created_by[creator] = created_by.get(creator, 0) + 1
        
        return {
            "total_transactions": len(transactions),
            "total_amount": total_amount,
            "total_my_share": total_my_share,
            "categories": categories,
            "groups": groups,
            "participants": participants,
            "created_by": created_by
        }
