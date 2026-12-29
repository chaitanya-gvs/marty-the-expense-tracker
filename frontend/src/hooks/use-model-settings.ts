"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { apiClient } from "@/lib/api/client";
import type {
  ConnectionProvider,
  ModelChoice,
  ModelConnectionInput,
  ModelTask,
} from "@/lib/types";

const MODEL_SETTINGS_QUERY_KEY = ["model-settings"];

export function useModelSettings() {
  return useQuery({
    queryKey: MODEL_SETTINGS_QUERY_KEY,
    queryFn: () => apiClient.getModelSettings(),
  });
}

/** Model names to suggest; a custom endpoint and LandingAI have none. */
export function useModelSuggestions(provider: ConnectionProvider | null) {
  return useQuery({
    queryKey: ["model-suggestions", provider],
    queryFn: () => apiClient.getModelSuggestions(provider!),
    enabled: provider !== null && provider !== "custom" && provider !== "landingai",
    staleTime: 60 * 60 * 1000,
  });
}

function useInvalidateModelSettings() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries({ queryKey: MODEL_SETTINGS_QUERY_KEY });
}

// Errors from these are shown next to their controls.
export function useSaveModelConnection() {
  const invalidate = useInvalidateModelSettings();
  return useMutation({
    mutationFn: ({ provider, input }: { provider: ConnectionProvider; input: ModelConnectionInput }) =>
      apiClient.saveModelConnection(provider, input),
    // The variables hold the API key: drop them as soon as nothing watches the
    // mutation. Callers reset() it after a successful save.
    gcTime: 0,
    onSuccess: () => {
      invalidate();
      toast.success("Connection saved");
    },
  });
}

export function useDeleteModelConnection() {
  const invalidate = useInvalidateModelSettings();
  return useMutation({
    mutationFn: (provider: ConnectionProvider) => apiClient.deleteModelConnection(provider),
    onSuccess: () => {
      invalidate();
      toast.success("Saved connection removed");
    },
  });
}

/** Makes paid calls, so it is a mutation: it runs only when asked to. */
export function useTestModelConnection() {
  return useMutation({
    mutationFn: ({ provider, model }: { provider: ConnectionProvider; model?: string }) =>
      apiClient.testModelConnection(provider, model),
  });
}

export function useSetDefaultModel() {
  const invalidate = useInvalidateModelSettings();
  return useMutation({
    mutationFn: (choice: ModelChoice | null) => apiClient.setDefaultModel(choice),
    onSuccess: () => {
      invalidate();
      toast.success("Default model saved");
    },
  });
}

export function useSetTaskModel(task: ModelTask) {
  const invalidate = useInvalidateModelSettings();
  return useMutation({
    mutationFn: (choice: ModelChoice | null) => apiClient.setTaskModel(task, choice),
    onSuccess: () => {
      invalidate();
      toast.success("Task model saved");
    },
  });
}
