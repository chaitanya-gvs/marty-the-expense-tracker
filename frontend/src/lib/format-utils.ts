/**
 * Utility functions for formatting that are safe for SSR/hydration
 */
import { format } from "date-fns";

/**
 * Safely format a number with locale-specific formatting
 * Returns a fallback string during SSR to prevent hydration mismatches
 */
export function formatCurrency(amount: number | null | undefined): string {
  if (amount === null || amount === undefined) return '₹0';
  
  // During SSR or if window is not available, use a simple format
  if (typeof window === 'undefined') {
    const formatted = amount.toFixed(2);
    // Trim trailing zeros
    return `₹${formatted.replace(/\.?0+$/, '')}`;
  }
  
  // On client side, use locale formatting and trim trailing zeros
  const formatted = amount.toLocaleString('en-IN', {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2
  });
  return `₹${formatted}`;
}

/**
 * A short label for an account: its name without the trailing type words
 * ("Axis Atlas Credit Card" -> "Axis Atlas", "Yes Bank Savings Account" -> "Yes Bank").
 * A name of one or two words ("Cash") is already short and is kept whole.
 */
export function shortAccountName(account: string | null | undefined): string {
  const name = (account ?? "").trim();
  const words = name.split(/\s+/).filter(Boolean);
  return words.length > 2 ? words.slice(0, -2).join(" ") : name;
}

/**
 * Safely format a date
 * Uses a consistent format during SSR to prevent hydration mismatches
 */
export function formatDate(dateString: string): string {
  try {
    const date = new Date(dateString);
    
    // During SSR or if window is not available, use a simple format
    if (typeof window === 'undefined') {
      return date.toISOString().split('T')[0]; // YYYY-MM-DD format
    }
    
    // On client side, use date-fns for better formatting
    return format(date, "MMM dd, yyyy");
  } catch {
    return dateString; // Return original string if parsing fails
  }
}
