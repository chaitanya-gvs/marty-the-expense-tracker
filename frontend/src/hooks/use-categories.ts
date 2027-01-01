"use client";

import {
  useQuery,
  useMutation,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { apiClient } from "@/lib/api/client";
import { Category } from "@/lib/types";
import { toast } from "sonner";

// Query keys
const CATEGORIES_QUERY_KEY = ["categories"];

// Cached data that carries a category's name. Screens look the category up by that
// name, so stale copies show a renamed category as "(deleted)".
const CATEGORY_DEPENDENT_KEYS = [
  "transactions",
  "transactions-infinite",
  "transaction",
  "budgets",
  "expense-analytics",
  "review-queue",
];

function invalidateCategoryData(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: CATEGORIES_QUERY_KEY });
  for (const key of CATEGORY_DEPENDENT_KEYS) {
    queryClient.invalidateQueries({ queryKey: [key] });
  }
}

// Get all categories
export function useCategories(transactionType?: "debit" | "credit") {
  return useQuery({
    queryKey: [...CATEGORIES_QUERY_KEY, transactionType || "all"],
    queryFn: () => apiClient.getCategories(transactionType),
    select: (response) => response.data || [],
  });
}

// Search categories
export function useSearchCategories(
  query: string,
  enabled: boolean = true,
  transactionType?: "debit" | "credit"
) {
  return useQuery({
    queryKey: [...CATEGORIES_QUERY_KEY, "search", query, transactionType || "all"],
    queryFn: () => apiClient.searchCategories(query, 20, transactionType),
    select: (response) => response.data || [],
    enabled: enabled && query.length > 0,
  });
}

// Get single category
export function useCategory(categoryId: string, enabled: boolean = true) {
  return useQuery({
    queryKey: [...CATEGORIES_QUERY_KEY, categoryId],
    queryFn: () => apiClient.getCategory(categoryId),
    select: (response) => response.data,
    enabled: enabled && !!categoryId,
  });
}

// Create category mutation
export function useCreateCategory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (categoryData: {
      name: string;
      color?: string;
      parent_id?: string;
      sort_order?: number;
      transaction_type?: "debit" | "credit" | null;
    }) => apiClient.createCategory(categoryData),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: CATEGORIES_QUERY_KEY });
      toast.success("Category created successfully");
    },
    onError: () => {
      toast.error("Failed to create category");
    },
  });
}

// Update category mutation
export function useUpdateCategory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      categoryId,
      categoryData,
    }: {
      categoryId: string;
      categoryData: {
        name?: string;
        color?: string;
        parent_id?: string;
        sort_order?: number;
        transaction_type?: "debit" | "credit" | null;
      };
    }) => apiClient.updateCategory(categoryId, categoryData),
    onSuccess: () => {
      invalidateCategoryData(queryClient);
      toast.success("Category updated successfully");
    },
    onError: () => {
      toast.error("Failed to update category");
    },
  });
}

// Delete category mutation
export function useDeleteCategory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (categoryId: string) => apiClient.deleteCategory(categoryId),
    onSuccess: () => {
      invalidateCategoryData(queryClient);
      toast.success("Category deleted successfully");
    },
    onError: () => {
      toast.error("Failed to delete category");
    },
  });
}

// Upsert category mutation
export function useUpsertCategory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (categoryData: {
      name: string;
      color?: string;
      parent_id?: string;
      sort_order?: number;
      transaction_type?: "debit" | "credit" | null;
    }) => apiClient.upsertCategory(categoryData),
    onSuccess: () => {
      invalidateCategoryData(queryClient);
      toast.success("Category saved successfully");
    },
    onError: () => {
      toast.error("Failed to save category");
    },
  });
}