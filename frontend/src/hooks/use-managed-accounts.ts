"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { apiClient } from "@/lib/api/client";
import type { AccountCreate, AccountUpdate } from "@/lib/types";

const MANAGED_ACCOUNTS_QUERY_KEY = ["managed-accounts"];

/** All accounts, inactive ones included. */
export function useManagedAccounts() {
  return useQuery({
    queryKey: MANAGED_ACCOUNTS_QUERY_KEY,
    queryFn: () => apiClient.getManagedAccounts(true),
  });
}

export function useParserKeys() {
  return useQuery({
    queryKey: ["parser-keys"],
    queryFn: () => apiClient.getParserKeys(),
  });
}

function useInvalidateAccounts() {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({ queryKey: MANAGED_ACCOUNTS_QUERY_KEY });
    // The account names offered by transaction filters.
    queryClient.invalidateQueries({ queryKey: ["accounts"] });
  };
}

// Create and update errors are shown inside the form, so they have no toast here.
export function useCreateAccount() {
  const invalidate = useInvalidateAccounts();
  return useMutation({
    mutationFn: (account: AccountCreate) => apiClient.createAccount(account),
    onSuccess: () => {
      invalidate();
      toast.success("Account added");
    },
  });
}

export function useUpdateAccount() {
  const queryClient = useQueryClient();
  const invalidate = useInvalidateAccounts();
  return useMutation({
    mutationFn: ({ id, changes }: { id: string; changes: AccountUpdate }) =>
      apiClient.updateAccount(id, changes),
    onSuccess: (_account, { changes }) => {
      // A rename moves transaction history, so anything cached may show the old name.
      if (changes.nickname !== undefined) queryClient.invalidateQueries();
      else invalidate();
      toast.success("Account updated");
    },
  });
}

export function useDeactivateAccount() {
  const invalidate = useInvalidateAccounts();
  return useMutation({
    mutationFn: (id: string) => apiClient.deactivateAccount(id),
    onSuccess: () => {
      invalidate();
      toast.success("Account deactivated");
    },
    onError: (error: Error) => {
      toast.error(error.message);
    },
  });
}
