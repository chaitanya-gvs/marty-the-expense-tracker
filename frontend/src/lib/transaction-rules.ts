import { formatCurrency } from "@/lib/format-utils";
import { Transaction } from "@/lib/types";

/**
 * Why the row cannot be split, or null if it can. Mirrors the backend's
 * `split_refusal`, which is what actually enforces it.
 */
export function splitRefusal(transaction: Transaction): string | null {
  if (transaction.is_grouped_expense) return "A group row cannot be split";
  if (transaction.group_id) return "Ungroup this first";
  if (transaction.is_shared) return "Unshare this first";
  return null;
}

/** A piece of a split row. Its split button shows the split instead of making one. */
export function isSplitPiece(transaction: Transaction): boolean {
  return !!transaction.split_id && transaction.is_split;
}

/**
 * What to review on a shared group row whose total has moved away from its
 * sharing, or null. Derived from the row, so it clears once the two agree.
 */
export function shareReviewMessage(transaction: Transaction): string | null {
  const { is_grouped_expense, is_shared, split_breakdown, direction, amount } = transaction;
  if (!is_grouped_expense || !is_shared) return null;
  if (direction === "credit" && amount !== 0) return "This total is now money in. Review sharing";
  if (split_breakdown?.mode !== "custom") return null;
  const sum = split_breakdown.entries.reduce((total, entry) => total + (entry.amount || 0), 0);
  // Compared in paise: a difference of exactly 0.01 must not be lost to float error
  if (Math.abs(Math.round((sum - amount) * 100)) <= 1) return null;
  return `Shares add up to ${formatCurrency(sum)}. Review`;
}
