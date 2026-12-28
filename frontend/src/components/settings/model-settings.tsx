"use client";

import { useId, useState, type FormEvent } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { ConfirmationDialog } from "@/components/ui/confirmation-dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  useDeleteModelConnection,
  useModelSettings,
  useModelSuggestions,
  useSaveModelConnection,
  useSetDefaultModel,
  useSetTaskModel,
  useTestModelConnection,
} from "@/hooks/use-model-settings";
import type {
  ConnectionProvider,
  CustomModelConnection,
  ModelChoice,
  ModelConnection,
  ModelSettings,
  ModelTestResult,
} from "@/lib/types";

export const PROVIDERS: Record<ConnectionProvider, string> = {
  openai: "OpenAI",
  anthropic: "Anthropic",
  gemini: "Gemini",
  landingai: "LandingAI",
  custom: "Own endpoint",
};

export const PROVIDER_IDS = Object.keys(PROVIDERS) as ConnectionProvider[];

/** Select items cannot have an empty value, so "no choice" needs one. */
const NONE = "none";

function ErrorText({ error }: { error: Error | null }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-600 dark:text-red-400 break-words">
      {error.message}
    </p>
  );
}

/** The model already chosen for a provider, which a test can use. */
function chosenModel(settings: ModelSettings, provider: ConnectionProvider) {
  if (provider === "custom") return settings.connections.custom.model;
  const choices = [...Object.values(settings.tasks), settings.default];
  return choices.find((c) => c?.provider === provider)?.model ?? null;
}

/** A model name: suggestions where there are any, and free text always. */
export function ModelField({
  label,
  provider,
  value,
  onChange,
}: {
  label: string;
  provider: ConnectionProvider;
  value: string;
  onChange: (model: string) => void;
}) {
  const id = useId();
  const { data } = useModelSuggestions(provider);

  return (
    <div className="min-w-0 flex-1 space-y-2">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        list={`${id}-suggestions`}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={data?.models.length ? "Choose or type a name" : "Type a model name"}
        autoComplete="off"
        spellCheck={false}
      />
      <datalist id={`${id}-suggestions`}>
        {data?.models.map((model) => <option key={model} value={model} />)}
      </datalist>
    </div>
  );
}

function TestResult({ result }: { result: ModelTestResult }) {
  if (!result.checked) {
    return (
      <p role="status" className="text-sm text-muted-foreground">
        {PROVIDERS[result.provider]} has no test. A key is set, but it has not been checked.
      </p>
    );
  }
  const checks = [
    ["Answers", result.answers],
    ["Structured data", result.structured],
    ["Reads PDFs", result.reads_pdf],
    ["Reads images", result.reads_images],
  ] as const;

  return (
    <div role="status" className="space-y-1 text-sm">
      <p className="text-muted-foreground break-words">Tested {result.model}</p>
      <ul className="flex flex-wrap gap-x-4 gap-y-1">
        {checks.map(([name, passed]) => (
          <li
            key={name}
            className={
              passed ? "text-green-700 dark:text-green-400" : "text-red-600 dark:text-red-400"
            }
          >
            {name}: {passed ? "yes" : "no"}
          </li>
        ))}
      </ul>
      {result.error && (
        <p className="text-red-600 dark:text-red-400 break-words">{result.error}</p>
      )}
    </div>
  );
}

/** Takes a provider's key. The field starts empty and the saved key is never shown. */
function KeyForm({ provider, onClose }: { provider: ConnectionProvider; onClose: () => void }) {
  const id = useId();
  const [apiKey, setApiKey] = useState("");
  const save = useSaveModelConnection();

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate(
      { provider, input: { api_key: apiKey } },
      {
        onSuccess: () => {
          setApiKey("");
          save.reset();
          onClose();
        },
      }
    );
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-2">
      <Label htmlFor={id}>{PROVIDERS[provider]} API key</Label>
      <div className="flex flex-wrap gap-2">
        <Input
          id={id}
          type="password"
          value={apiKey}
          onChange={(e) => setApiKey(e.target.value)}
          autoComplete="new-password"
          className="min-w-0 flex-1"
          required
          autoFocus
        />
        <Button type="submit" disabled={save.isPending}>
          {save.isPending ? "Saving..." : "Save key"}
        </Button>
        <Button type="button" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
      <ErrorText error={save.error} />
    </form>
  );
}

function EndpointForm({
  connection,
  onClose,
}: {
  connection: CustomModelConnection;
  onClose: () => void;
}) {
  const id = useId();
  const [baseUrl, setBaseUrl] = useState(connection.base_url ?? "");
  const [model, setModel] = useState(connection.model ?? "");
  const [apiKey, setApiKey] = useState("");
  const [removeKey, setRemoveKey] = useState(false);
  const save = useSaveModelConnection();
  const sameUrl = baseUrl.trim() === connection.base_url;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    // Leaving api_key out keeps the saved one; null removes it.
    const key = apiKey ? { api_key: apiKey } : removeKey ? { api_key: null } : {};
    save.mutate(
      { provider: "custom", input: { base_url: baseUrl, model, ...key } },
      {
        onSuccess: () => {
          setApiKey("");
          save.reset();
          onClose();
        },
      }
    );
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-3">
      <div className="space-y-2">
        <Label htmlFor={`${id}-url`}>URL</Label>
        <Input
          id={`${id}-url`}
          type="url"
          value={baseUrl}
          onChange={(e) => setBaseUrl(e.target.value)}
          placeholder="http://localhost:11434/v1"
          autoComplete="off"
          required
          autoFocus
        />
      </div>
      <div className="flex">
        <ModelField label="Model name" provider="custom" value={model} onChange={setModel} />
      </div>
      <div className="space-y-2">
        <Label htmlFor={`${id}-key`}>API key (optional)</Label>
        <Input
          id={`${id}-key`}
          type="password"
          value={apiKey}
          onChange={(e) => setApiKey(e.target.value)}
          autoComplete="new-password"
          disabled={removeKey}
        />
        {connection.key_set && (
          <>
            <p className="text-xs text-muted-foreground">
              {sameUrl
                ? "Leave blank to keep the saved key."
                : "The saved key is not sent to a new address. Enter the key for this one."}
            </p>
            {sameUrl && (
              <div className="flex items-center gap-2">
                <Checkbox
                  id={`${id}-remove-key`}
                  checked={removeKey}
                  onCheckedChange={(checked) => {
                    setRemoveKey(checked === true);
                    setApiKey("");
                  }}
                />
                <Label htmlFor={`${id}-remove-key`}>Remove the saved key</Label>
              </div>
            )}
          </>
        )}
      </div>
      <ErrorText error={save.error} />
      <div className="flex gap-2">
        <Button type="submit" disabled={save.isPending || !model.trim()}>
          {save.isPending ? "Saving..." : "Save endpoint"}
        </Button>
        <Button type="button" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

function keyText({ set, last4, source }: ModelConnection) {
  if (!set) return "Not connected";
  if (source === "env") return last4 ? `Key ••••${last4} from .env` : "Key from .env";
  return last4 ? `Key ••••${last4} saved in the app` : "Key saved in the app";
}

function ConnectionRow({
  provider,
  settings,
}: {
  provider: ConnectionProvider;
  settings: ModelSettings;
}) {
  const [editing, setEditing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [testModel, setTestModel] = useState("");
  const test = useTestModelConnection();
  const remove = useDeleteModelConnection();

  const connection = settings.connections[provider];
  const custom = provider === "custom" ? settings.connections.custom : null;
  const saved = chosenModel(settings, provider);
  // With no model chosen yet, the test has to be told which one to try.
  const needsModel = connection.set && provider !== "landingai" && !saved;
  const model = needsModel ? testModel.trim() : (saved ?? undefined);

  const openForm = () => {
    // Results and errors belong to the connection as it was.
    test.reset();
    remove.reset();
    setEditing(true);
  };

  return (
    <div className="border border-gray-200 dark:border-gray-700 rounded-lg p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-medium">{PROVIDERS[provider]}</h3>
            {connection.source === "env" && (
              <Badge variant="outline" className="text-xs">Configured in .env</Badge>
            )}
          </div>
          {custom?.set ? (
            <p className="text-sm text-muted-foreground break-all">
              {custom.base_url} · {custom.model} ·{" "}
              {custom.key_set ? (custom.last4 ? `key ••••${custom.last4}` : "key saved") : "no key"}
            </p>
          ) : (
            <p className="text-sm text-muted-foreground">{keyText(connection)}</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {connection.set && (
            <Button
              variant="outline"
              size="sm"
              disabled={test.isPending || (needsModel && !model)}
              onClick={() => test.mutate({ provider, model })}
            >
              {test.isPending ? "Testing..." : "Test"}
            </Button>
          )}
          {!editing && (
            <Button variant={connection.set ? "ghost" : "default"} size="sm" onClick={openForm}>
              {custom
                ? custom.set ? "Edit" : "Add endpoint"
                : connection.set ? "Replace key" : "Add key"}
            </Button>
          )}
          {connection.source === "app" && (
            <Button
              variant="ghost"
              size="sm"
              disabled={remove.isPending}
              onClick={() => setConfirming(true)}
            >
              Remove
            </Button>
          )}
        </div>
      </div>

      {needsModel && (
        <div className="flex">
          <ModelField
            label="Model to test"
            provider={provider}
            value={testModel}
            onChange={setTestModel}
          />
        </div>
      )}

      {editing &&
        (custom ? (
          <EndpointForm connection={custom} onClose={() => setEditing(false)} />
        ) : (
          <KeyForm provider={provider} onClose={() => setEditing(false)} />
        ))}

      {test.data && <TestResult result={test.data} />}
      <ErrorText error={test.error} />
      <ErrorText error={remove.error} />

      <ConfirmationDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={`Remove ${PROVIDERS[provider]}`}
        description={
          custom
            ? "Forget this endpoint and its key?"
            : "Forget the saved key? A key in .env applies again if there is one."
        }
        confirmText="Remove"
        variant="destructive"
        onConfirm={() => {
          test.reset();
          setEditing(false);
          remove.mutate(provider);
        }}
      />
    </div>
  );
}

/**
 * A connection and a model, saved together. Remount it (by `key`) when the
 * saved choice changes.
 */
function ChoiceForm({
  label,
  noneLabel,
  saved,
  settings,
  allowLandingAi = false,
  onSave,
  isPending,
  error,
}: {
  label: string;
  noneLabel: string;
  saved: ModelChoice | null;
  settings: ModelSettings;
  allowLandingAi?: boolean;
  onSave: (choice: ModelChoice | null) => void;
  isPending: boolean;
  error: Error | null;
}) {
  const id = useId();
  const [provider, setProvider] = useState<ConnectionProvider | null>(saved?.provider ?? null);
  const [model, setModel] = useState(saved?.model ?? "");

  const options = PROVIDER_IDS.filter(
    (p) =>
      (allowLandingAi || p !== "landingai") &&
      (settings.connections[p].set || p === saved?.provider)
  );
  const selected = provider && options.includes(provider) ? provider : null;
  const takesModel = selected !== null && selected !== "landingai";
  const choice: ModelChoice | null = selected
    ? { provider: selected, model: takesModel ? model.trim() || null : null }
    : null;
  const unchanged =
    choice?.provider === saved?.provider && (choice?.model ?? null) === (saved?.model ?? null);
  const incomplete = takesModel && selected !== "custom" && !choice?.model;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    onSave(choice);
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-2">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
        <div className="space-y-2">
          <Label htmlFor={id}>{label}</Label>
          <Select
            value={selected ?? NONE}
            onValueChange={(value) => {
              const next = value === NONE ? null : (value as ConnectionProvider);
              setProvider(next);
              if (next === saved?.provider) setModel(saved?.model ?? "");
              else setModel(next === "custom" ? (settings.connections.custom.model ?? "") : "");
            }}
          >
            <SelectTrigger id={id} className="w-full sm:w-48">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NONE}>{noneLabel}</SelectItem>
              {options.map((p) => (
                <SelectItem key={p} value={p}>
                  {PROVIDERS[p]}
                  {!settings.connections[p].set && " (not connected)"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        {takesModel && (
          <ModelField label="Model" provider={selected} value={model} onChange={setModel} />
        )}
        <Button type="submit" disabled={isPending || unchanged || incomplete}>
          {isPending ? "Saving..." : "Save"}
        </Button>
      </div>
      <ErrorText error={error} />
    </form>
  );
}

const choiceKey = (choice: ModelChoice | null) => `${choice?.provider}:${choice?.model}`;

export function ModelSettingsPanel() {
  const { data: settings, isLoading, error } = useModelSettings();
  const setDefault = useSetDefaultModel();
  const setExtraction = useSetTaskModel("statement_extraction");

  if (isLoading) {
    return <div className="h-32 bg-gray-200 dark:bg-gray-700 rounded animate-pulse" />;
  }
  if (!settings) {
    return (
      <p role="alert" className="text-sm text-red-600 dark:text-red-400">
        Could not load the model settings: {error?.message}
      </p>
    );
  }

  const extraction = settings.resolved.statement_extraction;
  const replacesLandingAi =
    settings.connections.landingai.set &&
    extraction.provider !== null &&
    extraction.provider !== "landingai";

  return (
    <>
      <Card>
        <CardHeader>
          <CardTitle>Connections</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-sm text-muted-foreground">
            A key saved here is used instead of one in .env. Test makes a few small paid calls to
            the model.
          </p>
          {PROVIDER_IDS.map((provider) => (
            <ConnectionRow key={provider} provider={provider} settings={settings} />
          ))}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Models</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <ChoiceForm
            key={choiceKey(settings.default)}
            label="Default model"
            noneLabel="No default"
            saved={settings.default}
            settings={settings}
            onSave={setDefault.mutate}
            isPending={setDefault.isPending}
            error={setDefault.error}
          />

          <details>
            <summary className="cursor-pointer text-sm font-medium">Choose per task</summary>
            <div className="pt-3">
              <ChoiceForm
                key={choiceKey(settings.tasks.statement_extraction)}
                label="Statement extraction"
                noneLabel="Use default"
                saved={settings.tasks.statement_extraction}
                settings={settings}
                allowLandingAi
                onSave={setExtraction.mutate}
                isPending={setExtraction.isPending}
                error={setExtraction.error}
              />
            </div>
          </details>

          <p className="text-sm text-muted-foreground">
            Statements are sent to the provider you choose. A Gemini key without billing lets
            Google use what you send to improve its products.
          </p>

          {replacesLandingAi && (
            <p role="status" className="text-sm font-medium break-words">
              Statement extraction will use {PROVIDERS[extraction.provider!]} ({extraction.model}),
              not LandingAI.
            </p>
          )}
          {!extraction.configured && (
            <p role="alert" className="text-sm text-amber-700 dark:text-amber-400 break-words">
              {extraction.error}.
            </p>
          )}
        </CardContent>
      </Card>
    </>
  );
}
