"use client";

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { motion, AnimatePresence } from "framer-motion";
import { X } from "lucide-react";
import { cn } from "@/lib/utils";

export type ModalSize = "sm" | "md" | "lg";

export interface ModalProps {
  open: boolean;
  onClose: () => void;
  /** Called on Ctrl/Cmd+Enter, so every overlay can be confirmed from the keyboard. */
  onSubmit?: () => void;
  size?: ModalSize;
  role?: "dialog" | "alertdialog";
  initialFocusRef?: React.RefObject<HTMLElement>;
  children: React.ReactNode;
  className?: string;
}

export interface ModalHeaderProps {
  icon?: React.ReactNode;
  title: string;
  subtitle?: string;
  onClose?: () => void;
  variant?: "split" | "transfer" | "link-parent" | "share";
  className?: string;
}

export interface ModalBodyProps {
  children: React.ReactNode;
  className?: string;
}

export interface ModalFooterProps {
  children: React.ReactNode;
  className?: string;
}

const sizeClasses: Record<ModalSize, string> = {
  sm: "w-[420px]",
  md: "w-[640px]",
  lg: "w-[820px]",
};

const variantColors: Record<string, { bg: string; text: string }> = {
  split: { bg: "bg-[#6366f1]/20", text: "text-[#6366f1]" },
  transfer: { bg: "bg-[#06b6d4]/20", text: "text-[#06b6d4]" },
  "link-parent": { bg: "bg-[#f59e0b]/20", text: "text-[#f59e0b]" },
  share: { bg: "bg-[#6366f1]/20", text: "text-[#6366f1]" },
};

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Open modals, oldest first. Only the topmost one reacts to the keyboard.
const openModalStack: symbol[] = [];

function getFocusable(root: HTMLElement): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden"
  );
}

// Popups rendered in portals (select lists, autocomplete suggestions, popovers) belong to the modal
// even though they live outside its DOM node.
const PORTAL_POPUP = '[data-radix-popper-content-wrapper], [role="listbox"], [role="menu"], [cmdk-root]';

export function Modal({
  open,
  onClose,
  onSubmit,
  size = "md",
  role = "dialog",
  initialFocusRef,
  children,
  className,
}: ModalProps) {
  const modalRef = useRef<HTMLDivElement>(null);
  const previousFocus = useRef<HTMLElement | null>(null);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    if (open) {
      previousFocus.current = document.activeElement as HTMLElement;
      const panel = modalRef.current;

      // A field inside the modal may already have taken focus (e.g. an autofocused input): keep it.
      if (panel && panel.contains(document.activeElement)) return;

      // Otherwise focus the requested element, else the first form field, else the first focusable.
      const focusable = panel ? getFocusable(panel) : [];
      const firstField = focusable.find((el) => /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName));
      const focusTarget = initialFocusRef?.current || firstField || focusable[0];

      focusTarget?.focus({ preventScroll: true });
    } else {
      // Restore focus when modal closes
      previousFocus.current?.focus();
    }
  }, [open, initialFocusRef]);

  const stackId = useRef(Symbol("modal"));
  // Latest onClose without re-running the effect (that would reshuffle the open-modal stack on every render).
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const onSubmitRef = useRef(onSubmit);
  onSubmitRef.current = onSubmit;

  useEffect(() => {
    if (!open) return;
    const id = stackId.current;
    openModalStack.push(id);

    const isTopmost = () => openModalStack[openModalStack.length - 1] === id;

    // Bubble phase: a field that uses Escape itself (closing its suggestion list) stops it first.
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === "Escape" && isTopmost() && !e.defaultPrevented) onCloseRef.current();
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      if (!isTopmost()) return;

      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && onSubmitRef.current) {
        e.preventDefault();
        onSubmitRef.current();
        return;
      }

      // Keep Tab inside the modal: wrap at the ends and pull focus back if it escaped to the page behind.
      if (e.key === "Tab") {
        const panel = modalRef.current;
        if (!panel) return;
        const active = document.activeElement as HTMLElement | null;
        if (active?.closest(PORTAL_POPUP)) return;

        const items = getFocusable(panel);
        if (items.length === 0) {
          e.preventDefault();
          return;
        }
        const first = items[0];
        const last = items[items.length - 1];
        const inside = !!active && panel.contains(active);

        if (!inside) {
          e.preventDefault();
          (e.shiftKey ? last : first).focus({ preventScroll: true });
        } else if (e.shiftKey && active === first) {
          e.preventDefault();
          last.focus({ preventScroll: true });
        } else if (!e.shiftKey && active === last) {
          e.preventDefault();
          first.focus({ preventScroll: true });
        }
      }
    };

    // If something outside the modal grabs focus (e.g. a click on the page behind), bring it back.
    const handleFocusIn = (e: FocusEvent) => {
      if (!isTopmost()) return;
      const panel = modalRef.current;
      const target = e.target as HTMLElement | null;
      if (!panel || !target || panel.contains(target) || target.closest(PORTAL_POPUP)) return;
      if (target.closest('[aria-modal="true"], [role="dialog"], [role="alertdialog"]')) return;
      getFocusable(panel)[0]?.focus({ preventScroll: true });
    };

    document.addEventListener("keydown", handleKeyDown, true);
    document.addEventListener("keydown", handleEscape);
    document.addEventListener("focusin", handleFocusIn);
    document.body.style.overflow = "hidden";

    return () => {
      document.removeEventListener("keydown", handleKeyDown, true);
      document.removeEventListener("keydown", handleEscape);
      document.removeEventListener("focusin", handleFocusIn);
      const at = openModalStack.indexOf(id);
      if (at >= 0) openModalStack.splice(at, 1);
      if (openModalStack.length === 0) document.body.style.overflow = "";
    };
  }, [open]);

  if (!mounted) return null;

  return createPortal(
    <AnimatePresence>
      {open && (
        <div
          className="fixed inset-0 z-40 flex items-start justify-center"
          role={role}
          aria-modal="true"
        >
          {/* Backdrop */}
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="fixed inset-0 bg-black/50 backdrop-blur-sm"
            onClick={onClose}
          />

          {/* Modal Panel */}
          <motion.div
            ref={modalRef}
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 8 }}
            transition={{ duration: 0.2 }}
            className={cn(
              "relative my-10 max-h-[calc(100vh-5rem)] overflow-hidden",
              "rounded-2xl border shadow-[0_10px_40px_rgba(0,0,0,0.45)]",
              "bg-[var(--modal-panel)] border-[var(--modal-border)]",
              sizeClasses[size],
              "max-md:w-[calc(100vw-24px)]",
              className
            )}
          >
            {children}
          </motion.div>
        </div>
      )}
    </AnimatePresence>,
    document.body
  );
}

function ModalHeader({
  icon,
  title,
  subtitle,
  onClose,
  variant = "split",
  className,
}: ModalHeaderProps) {
  const colors = variantColors[variant] || variantColors.split;
  const headerId = React.useId();

  return (
    <div
      className={cn(
        "sticky top-0 z-10 flex items-start justify-between gap-4",
        "border-b px-6 py-4",
        "bg-[var(--modal-panel-header)] border-[var(--modal-border)]",
        className
      )}
    >
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 mb-1">
          {icon && (
            <span
              className={cn(
                "inline-flex items-center gap-2 rounded-full px-2.5 py-1 text-xs",
                colors.bg,
                colors.text
              )}
            >
              {icon}
            </span>
          )}
          <h2
            id={headerId}
            className="text-lg font-semibold text-[var(--modal-text)] truncate"
          >
            {title}
          </h2>
        </div>
        {subtitle && (
          <p className="text-sm text-[var(--modal-muted)] mt-1">{subtitle}</p>
        )}
      </div>
      {onClose && (
        <button
          onClick={onClose}
          className={cn(
            "inline-flex h-8 w-8 items-center justify-center rounded-full",
            "text-[var(--modal-muted)] hover:text-[var(--modal-text)]",
            "hover:bg-muted/60 transition-colors",
            "focus:outline-none focus:ring-2 focus:ring-ring"
          )}
          aria-label="Close modal"
        >
          <X className="h-4 w-4" />
        </button>
      )}
    </div>
  );
}

function ModalBody({ children, className }: ModalBodyProps) {
  return (
    <div
      className={cn(
        "overflow-y-auto px-6 py-4",
        "max-h-[calc(70vh)]",
        "scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent",
        className
      )}
    >
      {children}
    </div>
  );
}

function ModalFooter({ children, className }: ModalFooterProps) {
  return (
    <div
      className={cn(
        "sticky bottom-0 flex items-center justify-end gap-3",
        "border-t px-6 py-3",
        "bg-gradient-to-t from-[var(--modal-panel)] to-transparent",
        "border-[var(--modal-border)]",
        className
      )}
    >
      {children}
    </div>
  );
}

Modal.Header = ModalHeader;
Modal.Body = ModalBody;
Modal.Footer = ModalFooter;

