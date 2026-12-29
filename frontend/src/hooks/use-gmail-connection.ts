"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { apiClient } from "@/lib/api/client";
import type { GmailSlot } from "@/lib/types";

const GMAIL_STATUS_QUERY_KEY = ["gmail-status"];

export function useGmailStatus() {
  return useQuery({
    queryKey: GMAIL_STATUS_QUERY_KEY,
    queryFn: () => apiClient.getGmailStatus(),
  });
}

function useInvalidateGmailStatus() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries({ queryKey: GMAIL_STATUS_QUERY_KEY });
}

// Client, connect and exchange errors are shown next to their controls.
export function useSaveGmailClient() {
  const invalidate = useInvalidateGmailStatus();
  return useMutation({
    mutationFn: ({ clientId, clientSecret }: { clientId: string; clientSecret: string }) =>
      apiClient.saveGmailClient(clientId, clientSecret),
    onSuccess: () => {
      invalidate();
      toast.success("OAuth client saved");
    },
  });
}

export function useSaveGmailAppPassword() {
  const invalidate = useInvalidateGmailStatus();
  return useMutation({
    mutationFn: ({ slot, email, password }: { slot: GmailSlot; email: string; password: string }) =>
      apiClient.saveGmailAppPassword(slot, email, password),
    onSuccess: (_, { email }) => {
      invalidate();
      toast.success(`Connected ${email}`);
    },
  });
}

export function useConnectGmail() {
  return useMutation({
    mutationFn: (slot: GmailSlot) => apiClient.connectGmail(slot),
  });
}

export function useExchangeGmailRedirect() {
  const invalidate = useInvalidateGmailStatus();
  return useMutation({
    mutationFn: (redirectUrl: string) => apiClient.exchangeGmailRedirect(redirectUrl),
    onSuccess: ({ email }) => {
      invalidate();
      toast.success(`Connected ${email}`);
    },
  });
}

export function useDisconnectGmail() {
  const invalidate = useInvalidateGmailStatus();
  return useMutation({
    mutationFn: (slot: GmailSlot) => apiClient.disconnectGmail(slot),
    onSuccess: () => {
      invalidate();
      toast.success("Gmail disconnected");
    },
    onError: (error: Error) => {
      toast.error(error.message);
    },
  });
}
