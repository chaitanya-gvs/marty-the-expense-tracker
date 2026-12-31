import { useQuery, useMutation, useQueryClient, useInfiniteQuery, keepPreviousData, type QueryClient } from "@tanstack/react-query";
import { apiClient } from "@/lib/api/client";
import { Transaction, TransactionFilters, TransactionSort, PaginationParams, SplitBreakdown } from "@/lib/types";

// Import useTags to invalidate tags query

/**
 * Mark every transaction list stale so it refetches in place.
 * Deliberately NOT removeQueries: removing the cache empties the list, which
 * unmounts the table and resets the user's scroll position.
 */
export function invalidateTransactionLists(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: ["transactions"] });
  queryClient.invalidateQueries({ queryKey: ["transactions-infinite"] });
}

export function useTransactions(
  filters?: TransactionFilters,
  sort?: TransactionSort,
  pagination?: PaginationParams,
  options?: { enabled?: boolean }
) {
  return useQuery({
    queryKey: ["transactions", filters, sort, pagination],
    queryFn: () => apiClient.getTransactions(filters, sort, pagination),
    enabled: options?.enabled !== false,
  });
}

export function useInfiniteTransactions(
  filters?: TransactionFilters,
  sort?: TransactionSort
) {
  return useInfiniteQuery({
    queryKey: ["transactions-infinite", filters, sort],
    queryFn: ({ pageParam = 1 }) =>
      apiClient.getTransactions(filters, sort, { page: pageParam - 1, limit: 100 }),
    getNextPageParam: (lastPage) => {
      const { pagination } = lastPage;
      return pagination && pagination.page < pagination.total_pages ? pagination.page + 1 : undefined;
    },
    initialPageParam: 1,
    placeholderData: keepPreviousData,
  });
}

export function useTransaction(id: string) {
  return useQuery({
    queryKey: ["transaction", id],
    queryFn: () => apiClient.getTransaction(id),
    enabled: !!id,
  });
}

export function useCreateTransaction() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (transaction: Omit<Transaction, "id" | "created_at" | "updated_at" | "status">) =>
      apiClient.createTransaction(transaction),
    onSuccess: () => {
      invalidateTransactionLists(queryClient);
    },
  });
}

const GROUP_TOTAL_FIELDS = [
  "amount",
  "direction",
  "split_share_amount",
  "is_shared",
  "split_breakdown",
  "is_deleted",
] as const;

export function useUpdateTransaction() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, updates }: { id: string; updates: Partial<Transaction> }) =>
      apiClient.updateTransaction(id, updates),
    onMutate: async ({ id, updates }) => {
      // Cancel any outgoing refetches (so they don't overwrite our optimistic update)
      await queryClient.cancelQueries({ queryKey: ["transactions-infinite"] });
      await queryClient.cancelQueries({ queryKey: ["transactions"] });
      await queryClient.cancelQueries({ queryKey: ["transaction", id] });

      // Snapshot the previous value for rollback
      const previousInfiniteQueries = queryClient.getQueriesData({ 
        queryKey: ["transactions-infinite"] 
      });
      const previousQueries = queryClient.getQueriesData({ 
        queryKey: ["transactions"] 
      });
      const previousTransaction = queryClient.getQueryData(["transaction", id]);

      // Optimistically update all infinite query caches
      queryClient.setQueriesData<{ pages: Array<{ data: Transaction[] }> }>(
        { queryKey: ["transactions-infinite"] },
        (old) => {
          if (!old) return old;
          return {
            ...old,
            pages: old.pages.map((page) => ({
              ...page,
              data: page.data.map((transaction) =>
                transaction.id === id
                  ? { ...transaction, ...updates }
                  : transaction
              ),
            })),
          };
        }
      );

      // Optimistically update regular query caches
      queryClient.setQueriesData<{ data: Transaction[] }>(
        { queryKey: ["transactions"] },
        (old) => {
          if (!old) return old;
          return {
            ...old,
            data: old.data.map((transaction) =>
              transaction.id === id
                ? { ...transaction, ...updates }
                : transaction
            ),
          };
        }
      );

      // Optimistically update single transaction cache
      queryClient.setQueryData<Transaction>(
        ["transaction", id],
        (old) => (old ? { ...old, ...updates } : old)
      );

      return { previousInfiniteQueries, previousQueries, previousTransaction };
    },
    onError: (err, variables, context) => {
      // Rollback on error
      if (context?.previousInfiniteQueries) {
        context.previousInfiniteQueries.forEach(([queryKey, data]) => {
          queryClient.setQueryData(queryKey, data);
        });
      }
      if (context?.previousQueries) {
        context.previousQueries.forEach(([queryKey, data]) => {
          queryClient.setQueryData(queryKey, data);
        });
      }
      if (context?.previousTransaction) {
        queryClient.setQueryData(["transaction", variables.id], context.previousTransaction);
      }
    },
    onSuccess: (data, variables) => {
      // Update cache with the actual response from the server
      const updatedTransaction = data.data;

      // Update all infinite query caches with the actual response
      queryClient.setQueriesData<{ pages: Array<{ data: Transaction[] }> }>(
        { queryKey: ["transactions-infinite"] },
        (old) => {
          if (!old) return old;
          return {
            ...old,
            pages: old.pages.map((page) => ({
              ...page,
              data: page.data.map((transaction) =>
                transaction.id === variables.id
                  ? updatedTransaction
                  : transaction
              ),
            })),
          };
        }
      );

      // Update regular query caches with the actual response
      queryClient.setQueriesData<{ data: Transaction[] }>(
        { queryKey: ["transactions"] },
        (old) => {
          if (!old) return old;
          return {
            ...old,
            data: old.data.map((transaction) =>
              transaction.id === variables.id
                ? updatedTransaction
                : transaction
            ),
          };
        }
      );

      // Update single transaction cache
      queryClient.setQueryData(["transaction", variables.id], updatedTransaction);

      // A member's change also changes its group row, which this response does not carry
      const changesGroupTotal =
        "group_id" in variables.updates ||
        (!!updatedTransaction.group_id &&
          GROUP_TOTAL_FIELDS.some((field) => field in variables.updates));
      if (changesGroupTotal) invalidateTransactionLists(queryClient);
    },
  });
}


export function useGroupTransfer() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (transactionIds: string[]) =>
      apiClient.groupTransfer(transactionIds),
    onSuccess: async () => {
      // Use refetchQueries to wait for the refetch to complete
      await queryClient.refetchQueries({ queryKey: ["transactions-infinite"] });
      await queryClient.refetchQueries({ queryKey: ["transactions"] });
    },
  });
}

export function useSplitTransaction() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ 
      transactionId, 
      parts, 
      deleteOriginal 
    }: { 
      transactionId: string; 
      parts: Array<{
        description: string;
        amount: number;
        category?: string;
        subcategory?: string;
        tags?: string[];
        notes?: string;
      }>;
      deleteOriginal?: boolean;
    }) =>
      apiClient.splitTransaction(transactionId, parts, deleteOriginal),
    onSuccess: async () => {
      invalidateTransactionLists(queryClient);
    },
  });
}

export function useUpdateTransactionSplit() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, splitBreakdown, myShareAmount }: { id: string; splitBreakdown: SplitBreakdown; myShareAmount: number }) =>
      apiClient.updateTransactionSplit(id, splitBreakdown, myShareAmount),
    onSuccess: (data, variables) => {
      // Invalidate and refetch all transaction queries
      queryClient.invalidateQueries({ queryKey: ["transactions"] });
      queryClient.invalidateQueries({ queryKey: ["transactions-infinite"] });
      queryClient.invalidateQueries({ queryKey: ["transaction", variables.id] });
    },
  });
}

export function useClearTransactionSplit() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => apiClient.clearTransactionSplit(id),
    onSuccess: (data, variables) => {
      // Invalidate and refetch all transaction queries
      queryClient.invalidateQueries({ queryKey: ["transactions"] });
      queryClient.invalidateQueries({ queryKey: ["transactions-infinite"] });
      queryClient.invalidateQueries({ queryKey: ["transaction", variables] });
    },
  });
}

export function useBulkUpdateTransactions() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ transactionIds, updates }: { transactionIds: string[]; updates: Partial<Transaction> }) =>
      apiClient.bulkUpdateTransactions(transactionIds, updates),
    onSuccess: async (response) => {
      // Invalidate tags query in case new tags were created
      queryClient.invalidateQueries({ queryKey: ["tags"] });

      const result = response.data;
      const updatedTransactions = Array.isArray(result) ? result : result.updated_transactions;

      if (updatedTransactions.length > 0) {
        // Update infinite query cache with the returned data
        queryClient.setQueriesData<{ pages: Array<{ data: Transaction[]; pagination?: { page: number; total_pages: number } }> }>(
          { queryKey: ["transactions-infinite"] },
          (old) => {
            if (!old) return old;
            return {
              ...old,
              pages: old.pages.map((page) => ({
                ...page,
                data: page.data.map((transaction) => {
                  const updatedTx = updatedTransactions.find(t => t.id === transaction.id);
                  return updatedTx ?? transaction;
                })
              }))
            };
          }
        );

        // Update regular query cache
        queryClient.setQueriesData<{ data: Transaction[] }>(
          { queryKey: ["transactions"] },
          (old) => {
            if (!old) return old;
            return {
              ...old,
              data: old.data.map((transaction) => {
                const updated = updatedTransactions.find(t => t.id === transaction.id);
                return updated || transaction;
              })
            };
          }
        );
      }

      // Invalidate to trigger refetch for any queries that weren't updated
      queryClient.invalidateQueries({ queryKey: ["transactions"] });
      queryClient.invalidateQueries({ queryKey: ["transactions-infinite"] });
    },
  });
}

export function useDeleteTransaction() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => apiClient.deleteTransaction(id),
    onSuccess: () => {
      invalidateTransactionLists(queryClient);
    },
  });
}

export function useBulkDeleteTransactions() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (transactionIds: string[]) => {
      // Use bulk update to set is_deleted = true for all transactions
      return apiClient.bulkUpdateTransactions(transactionIds, { is_deleted: true });
    },
    onSuccess: () => {
      invalidateTransactionLists(queryClient);
    },
  });
}

