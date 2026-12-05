import { useCallback } from "react";

/**
 * Callback ref that focuses an element once on mount WITHOUT scrolling.
 * Plain `autoFocus` / `.focus()` scroll the page to reveal the element, which
 * misfires for portaled popovers that are still off-screen while measuring —
 * the "page jumps when I press Enter / save a category" bug.
 */
export function useFocusOnMount<T extends HTMLElement>() {
  return useCallback((el: T | null) => {
    if (el) el.focus({ preventScroll: true });
  }, []);
}
