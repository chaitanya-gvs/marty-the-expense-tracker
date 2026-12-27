"use client";

import React, { useState, useEffect, useRef } from "react";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { Loader2 } from "lucide-react";
import { apiClient } from "@/lib/api/client";
import { useQuery } from "@tanstack/react-query";
import {
  Popover,
  PopoverAnchor,
  PopoverContent,
} from "@/components/ui/popover";

interface FieldAutocompleteProps {
  fieldName: string;
  value: string;
  onValueChange: (value: string) => void;
  onSave?: (value?: string) => void;
  /** Called when the user picks a suggestion (click, Enter or Tab on a highlighted option). */
  onSuggestionSelected?: (value: string) => void;
  onCancel?: () => void;
  onTabNext?: () => void;
  onTabPrevious?: () => void;
  placeholder?: string;
  className?: string;
  disabled?: boolean;
  /** Focus the input when it mounts (default true; inline editors rely on it). */
  autoFocus?: boolean;
  /** Open the suggestion list as soon as the input is focused (default true). When false it opens on typing or ArrowDown. */
  suggestOnFocus?: boolean;
}

export function FieldAutocomplete({
  fieldName,
  value,
  onValueChange,
  onSave,
  onSuggestionSelected,
  onCancel,
  onTabNext,
  onTabPrevious,
  placeholder = "Type to search...",
  className,
  disabled = false,
  autoFocus = true,
  suggestOnFocus = true,
}: FieldAutocompleteProps) {
  const [inputValue, setInputValue] = useState(value);
  // What the user actually typed. Suggestions are searched with this, not with the previewed option,
  // so the list stays put while the arrow keys / mouse move through it.
  const [query, setQuery] = useState(value);
  const previewSource = useRef<"keyboard" | "mouse" | null>(null);
  const [showSuggestions, setShowSuggestions] = useState(false);
  const [hoveredIndex, setHoveredIndex] = useState(-1);
  const inputRef = useRef<HTMLInputElement>(null);
  // Focus on mount without scrolling the page (autoFocus would scroll)
  useEffect(() => {
    if (autoFocus) inputRef.current?.focus({ preventScroll: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Fetch suggestions based on current input
  const { data: suggestions = [], isLoading } = useQuery({
    queryKey: ["field-values", fieldName, query],
    queryFn: async () => {
      const response = await apiClient.getFieldValues(
        fieldName,
        query.trim() || undefined,
        20
      );
      return response.data || [];
    },
    enabled: showSuggestions,
    staleTime: 60000, // Cache for 1 minute
  });

  // Filter suggestions to show only those that aren't exact matches
  const filteredSuggestions = suggestions.filter(
    (suggestion) => suggestion.toLowerCase() !== query.toLowerCase()
  );

  // Parent changed the value (not a preview we made ourselves): adopt it as both text and query.
  useEffect(() => {
    if (previewSource.current === null) {
      setQuery(value);
    }
    setInputValue(value);
  }, [value]);

  // Show an option in the input as editable text (caret at the end), keeping the typed query.
  const previewSuggestion = (index: number, source: "keyboard" | "mouse") => {
    const suggestion = filteredSuggestions[index];
    if (suggestion === undefined) return;
    previewSource.current = source;
    setHoveredIndex(index);
    setInputValue(suggestion);
    onValueChange(suggestion);
    if (source === "keyboard") {
      const input = inputRef.current;
      if (input) {
        requestAnimationFrame(() => input.setSelectionRange(suggestion.length, suggestion.length));
      }
    }
  };

  // Put the typed text back (Escape, or the mouse leaving the list after a hover preview).
  const restoreQuery = () => {
    previewSource.current = null;
    setHoveredIndex(-1);
    setInputValue(query);
    onValueChange(query);
  };

  const handleInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const newValue = e.target.value;
    previewSource.current = null;
    setInputValue(newValue);
    setQuery(newValue);
    onValueChange(newValue);
    setHoveredIndex(-1);
    setShowSuggestions(true);
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Enter") {
      // Always prevent default and stop propagation to avoid form submission
      e.preventDefault();
      e.stopPropagation();

      if (!showSuggestions || filteredSuggestions.length === 0) {
        onSave?.(inputValue);
        return;
      }

      // Handle Enter with suggestions
      if (hoveredIndex >= 0 && hoveredIndex < filteredSuggestions.length) {
        selectSuggestion(filteredSuggestions[hoveredIndex]);
      } else {
        onSave?.(inputValue);
      }
      return;
    }

    if (e.key === "Tab") {
      // Inline editors move to the neighbouring cell themselves. Anywhere else (e.g. inside a modal)
      // Tab must keep its normal job of moving focus to the next field.
      if (onTabNext || onTabPrevious) e.preventDefault();
      // If suggestions are active and an item is hovered, select it
      if (showSuggestions && hoveredIndex >= 0 && hoveredIndex < filteredSuggestions.length) {
        const suggestion = filteredSuggestions[hoveredIndex];
        setInputValue(suggestion);
        onValueChange(suggestion);
        onSuggestionSelected?.(suggestion);
        // Save using the suggestion logic but we handle navigation manually here
        onSave?.(suggestion);
      } else {
        // Just save current input
        onSave?.(inputValue);
      }

      // Navigate
      if (e.shiftKey) {
        onTabPrevious?.();
      } else {
        onTabNext?.();
      }
      return;
    }

    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (showSuggestions) {
        if (previewSource.current !== null) restoreQuery();
        setShowSuggestions(false);
      } else {
        onCancel?.();
      }
      return;
    }

    if (!showSuggestions && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      setShowSuggestions(true);
      return;
    }

    if (!showSuggestions || filteredSuggestions.length === 0) {
      return;
    }

    switch (e.key) {
      case 'ArrowDown':
        e.preventDefault();
        previewSuggestion((hoveredIndex + 1) % filteredSuggestions.length, "keyboard");
        break;
      case 'ArrowUp':
        e.preventDefault();
        previewSuggestion(
          hoveredIndex <= 0 ? filteredSuggestions.length - 1 : hoveredIndex - 1,
          "keyboard"
        );
        break;
    }
  };

  const selectSuggestion = (suggestion: string) => {
    previewSource.current = null;
    setInputValue(suggestion);
    setQuery(suggestion);
    onValueChange(suggestion);
    setShowSuggestions(false);
    onSuggestionSelected?.(suggestion);
    // Automatically save when a suggestion is selected
    setTimeout(() => {
      onSave?.(suggestion);
    }, 0);
  };

  const handleFocus = () => {
    if (suggestOnFocus) setShowSuggestions(true);
  };

  const handleBlur = () => {
    setShowSuggestions(false);
  };

  return (
    <Popover open={showSuggestions && (filteredSuggestions.length > 0 || isLoading)}>
      <PopoverAnchor asChild>
        <div className="w-full">
          <Input
            ref={inputRef}
            type="text"
            value={inputValue}
            onChange={handleInputChange}
            onKeyDown={handleKeyDown}
            onFocus={handleFocus}
            onBlur={handleBlur}
            placeholder={placeholder}
            className={cn("w-full", className)}
            disabled={disabled}
          />
        </div>
      </PopoverAnchor>
      <PopoverContent
        className="w-[var(--radix-popover-trigger-width)] p-0 max-h-60 overflow-y-auto"
        align="start"
        sideOffset={4}
        onOpenAutoFocus={(e) => e.preventDefault()}
        onMouseLeave={() => {
          if (previewSource.current === "mouse") restoreQuery();
          else if (previewSource.current === null) setHoveredIndex(-1);
        }}
      >
        {isLoading ? (
          <div className="px-3 py-2 text-sm text-muted-foreground flex items-center gap-2">
            <Loader2 className="h-3 w-3 animate-spin" />
            Loading suggestions...
          </div>
        ) : (
          filteredSuggestions.map((suggestion, index) => (
            <div
              key={`${suggestion}-${index}`}
              className={cn(
                "px-3 py-2 cursor-pointer select-none text-sm transition-colors",
                "hover:bg-accent hover:text-accent-foreground",
                hoveredIndex === index && "bg-accent text-accent-foreground"
              )}
              onMouseDown={(e) => {
                e.preventDefault();
                e.stopPropagation();
                selectSuggestion(suggestion);
              }}
              onMouseEnter={() => previewSuggestion(index, "mouse")}
            >
              {suggestion}
            </div>
          ))
        )}
      </PopoverContent>
    </Popover>
  );
}

