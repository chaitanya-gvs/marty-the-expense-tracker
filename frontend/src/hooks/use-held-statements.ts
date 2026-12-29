import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { apiClient } from "@/lib/api/client";
import type { ModelChoice } from "@/lib/types";

const HELD_STATEMENTS_QUERY_KEY = ["held-statements"];

/** Rows were saved: they show as transactions, and some may need a review. */
function useInvalidateSaved() {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({ queryKey: HELD_STATEMENTS_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: ["review-queue"] });
    queryClient.invalidateQueries({ queryKey: ["transactions"] });
    queryClient.invalidateQueries({ queryKey: ["transactions-infinite"] });
  };
}

/** Held statements, asked for again while one is being extracted, with a message when that ends. */
export function useHeldStatements() {
  const invalidateSaved = useInvalidateSaved();
  const extracting = useRef(new Map<string, string>()); // id -> account
  const query = useQuery({
    queryKey: HELD_STATEMENTS_QUERY_KEY,
    queryFn: () => apiClient.getHeldStatements(),
    refetchInterval: ({ state }) => (state.data?.some((s) => s.in_progress) ? 5000 : false),
  });

  const statements = query.data;
  useEffect(() => {
    if (!statements) return;
    for (const [id, account] of extracting.current) {
      const statement = statements.find((s) => s.id === id);
      if (statement?.in_progress) continue;
      // A statement leaves the list only once its rows are saved.
      if (!statement) {
        toast.success(`${account}: the new extraction adds up and its rows are saved`);
        invalidateSaved();
      } else if (statement.last_error) {
        toast.error(`${account}: ${statement.last_error}`);
      } else {
        toast.warning(`${account}: extraction finished, still held`);
      }
    }
    extracting.current = new Map(
      statements.filter((s) => s.in_progress === "reextract").map((s) => [s.id, s.account])
    );
  }, [statements, invalidateSaved]);

  return query;
}

// Errors from these are shown on the statement's card.
export function useAcceptHeldStatement() {
  const invalidateSaved = useInvalidateSaved();
  return useMutation({
    mutationFn: ({ id, updatedAt }: { id: string; updatedAt: string }) =>
      apiClient.acceptHeldStatement(id, updatedAt),
    onSuccess: () => toast.success("Statement accepted and saved"),
    // After a failure too: the statement may have changed or be gone.
    onSettled: invalidateSaved,
  });
}

/** Costs money, so it runs only when asked to. */
export function useReextractHeldStatement() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, choice }: { id: string; choice: ModelChoice | null }) =>
      apiClient.reextractHeldStatement(id, choice),
    onSettled: () => queryClient.invalidateQueries({ queryKey: HELD_STATEMENTS_QUERY_KEY }),
  });
}
