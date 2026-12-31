"use client";

import { useState, type FormEvent } from "react";
import { Edit, Plus, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ConfirmationDialog } from "@/components/ui/confirmation-dialog";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import {
  useCreateAccount,
  useDeactivateAccount,
  useManagedAccounts,
  useParserKeys,
  useUpdateAccount,
} from "@/hooks/use-managed-accounts";
import type { AccountCreate, AccountType, AccountUpdate, ManagedAccount } from "@/lib/types";

const ACCOUNT_TYPES: Record<AccountType, string> = {
  credit_card: "Credit card",
  savings: "Savings",
  current: "Current",
  cash: "Cash",
};

const NO_PARSER = "none";

function toForm(account: ManagedAccount | null) {
  return {
    nickname: account?.nickname ?? "",
    bank_name: account?.bank_name ?? "",
    account_type: account?.account_type ?? ("credit_card" as AccountType),
    account_number: account?.account_number ?? "",
    statement_sender: account?.statement_sender ?? "",
    statement_password: "",
    alert_sender: account?.alert_sender ?? "",
    statement_match: account?.statement_match ?? "",
    parser_key: account?.parser_key ?? "",
    billing_cycle_start: account?.billing_cycle_start?.toString() ?? "",
  };
}

type AccountForm = ReturnType<typeof toForm>;

function toPayload(form: AccountForm): AccountCreate {
  if (form.account_type === "cash") {
    // Cash has no bank, statements or alerts: only the nickname matters.
    const nickname = form.nickname.trim();
    return {
      nickname,
      bank_name: form.bank_name.trim() || nickname,
      account_type: "cash",
      account_number: form.account_number.trim() || "cash",
      statement_sender: "",
      statement_password: "",
      alert_sender: null,
      statement_match: null,
      parser_key: null,
      billing_cycle_start: null,
    };
  }
  return {
    ...form,
    nickname: form.nickname.trim(),
    bank_name: form.bank_name.trim(),
    account_number: form.account_number.trim(),
    statement_sender: form.statement_sender.trim(),
    alert_sender: form.alert_sender.trim() || null,
    statement_match: form.statement_match.trim() || null,
    parser_key: form.parser_key || null,
    billing_cycle_start: form.billing_cycle_start ? Number(form.billing_cycle_start) : null,
  };
}

/** Only what was edited, so a blank password leaves the stored one alone. */
function toChanges(form: AccountForm, account: ManagedAccount): AccountUpdate {
  const before = toPayload(toForm(account));
  return Object.fromEntries(
    Object.entries(toPayload(form)).filter(
      ([key, value]) => value !== before[key as keyof AccountCreate]
    )
  );
}

interface AccountFormDialogProps {
  /** The account being edited, or null to add one. */
  account: ManagedAccount | null;
  onClose: () => void;
}

/** Mounted only while open, so each opening starts from fresh state. */
function AccountFormDialog({ account, onClose }: AccountFormDialogProps) {
  const [form, setForm] = useState(() => toForm(account));
  const { data: parserKeys = [] } = useParserKeys();
  const createAccount = useCreateAccount();
  const updateAccount = useUpdateAccount();
  const isSaving = createAccount.isPending || updateAccount.isPending;
  const error = createAccount.error ?? updateAccount.error;

  const set = (field: keyof AccountForm, value: string) =>
    setForm((current) => ({ ...current, [field]: value }));

  const isCash = form.account_type === "cash";

  // Keep the account's own key selectable even if the server no longer lists it.
  const keys = parserKeys.map((parser) => parser.key);
  if (form.parser_key && !keys.includes(form.parser_key)) keys.push(form.parser_key);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    try {
      if (account) {
        const changes = toChanges(form, account);
        if (Object.keys(changes).length > 0) {
          await updateAccount.mutateAsync({ id: account.id, changes });
        }
      } else {
        await createAccount.mutateAsync(toPayload(form));
      }
      onClose();
    } catch {
      // Shown in the form from the mutation's error.
    }
  };

  const textField = (
    field: keyof AccountForm,
    label: string,
    props: React.ComponentProps<typeof Input> = {},
    help?: string
  ) => (
    <div className="space-y-2">
      <Label htmlFor={`account-${field}`}>{label}</Label>
      <Input
        id={`account-${field}`}
        value={form[field]}
        onChange={(e) => set(field, e.target.value)}
        {...props}
      />
      {help && <p className="text-xs text-muted-foreground">{help}</p>}
    </div>
  );

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{account ? "Edit account" : "Add account"}</DialogTitle>
        </DialogHeader>
        <form onSubmit={handleSubmit} className="space-y-4">
          {textField("nickname", "Nickname", { required: true })}
          {!isCash && textField("bank_name", "Bank name", { required: true })}
          <div className="space-y-2">
            <Label htmlFor="account-type">Account type</Label>
            <Select value={form.account_type} onValueChange={(value) => set("account_type", value)}>
              <SelectTrigger id="account-type">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {Object.entries(ACCOUNT_TYPES).map(([value, label]) => (
                  <SelectItem key={value} value={value}>{label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          {isCash && (
            <p className="text-sm text-muted-foreground">
              Cash has no statements. Add its transactions by hand, or move them here from another account.
            </p>
          )}
          {!isCash && (
            <>
              {textField("account_number", "Account number", { required: true })}
              {textField(
                "statement_sender",
                "Statement sender",
                { required: true },
                "Email address statements come from. Separate several with commas."
              )}
              {textField(
                "statement_password",
                "Statement password",
                { type: "password", autoComplete: "new-password", required: !account },
                account
                  ? account.has_password
                    ? "A password is saved. Leave blank to keep it."
                    : "No password is saved."
                  : "Used to open the statement PDF. It is never shown again."
              )}
              {textField("alert_sender", "Alert sender (optional)")}
              {textField(
                "statement_match",
                "Statement match (optional)",
                {},
                "Only needed if two accounts get statements from the same address"
              )}
              <div className="space-y-2">
                <Label htmlFor="account-parser">Statement parser</Label>
                <Select
                  value={form.parser_key || NO_PARSER}
                  onValueChange={(value) => set("parser_key", value === NO_PARSER ? "" : value)}
                >
                  <SelectTrigger id="account-parser">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NO_PARSER}>None (extraction not set up)</SelectItem>
                    {keys.map((key) => (
                      <SelectItem key={key} value={key}>{key}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {textField("billing_cycle_start", "Billing cycle start day (optional)", {
                type: "number",
                min: 1,
                max: 31,
              })}
            </>
          )}
          {error && (
            <p role="alert" className="text-sm text-red-600 dark:text-red-400">
              {error.message}
            </p>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={isSaving}>
              {isSaving ? "Saving..." : account ? "Save changes" : "Add account"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function AccountsManager() {
  const { data: accounts = [], isLoading, error } = useManagedAccounts();
  const updateAccount = useUpdateAccount();
  const deactivateAccount = useDeactivateAccount();
  // undefined: closed; null: adding; an account: editing it.
  const [editing, setEditing] = useState<ManagedAccount | null | undefined>(undefined);
  const [deactivating, setDeactivating] = useState<ManagedAccount | null>(null);

  const active = accounts.filter((account) => account.is_active);
  const inactive = accounts.filter((account) => !account.is_active);

  const reactivate = (account: ManagedAccount) =>
    updateAccount.mutate(
      { id: account.id, changes: { is_active: true } },
      { onError: (e) => toast.error(e.message) }
    );

  const renderAccount = (account: ManagedAccount) => (
    <div
      key={account.id}
      className="border border-gray-200 dark:border-gray-700 rounded-lg p-4 flex items-center justify-between gap-3"
    >
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="font-medium">{account.nickname ?? account.bank_name}</h3>
          <Badge variant="secondary" className="text-xs">{ACCOUNT_TYPES[account.account_type]}</Badge>
          {!account.parser_key && account.account_type !== "cash" && (
            <Badge variant="outline" className="text-xs">Extraction not set up yet</Badge>
          )}
        </div>
        {account.account_type !== "cash" && (
          <p className="text-sm text-muted-foreground break-words">
            {account.bank_name} · {account.account_number} · {account.statement_sender}
          </p>
        )}
        {account.last_statement_date && (
          <p className="text-xs text-muted-foreground">
            Last statement: {account.last_statement_date}
          </p>
        )}
      </div>
      <div className="flex flex-shrink-0 items-center gap-1">
        <Button
          variant="ghost"
          size="sm"
          aria-label={`Edit ${account.nickname}`}
          onClick={() => setEditing(account)}
        >
          <Edit className="h-4 w-4" />
        </Button>
        {account.is_active ? (
          <Button
            variant="ghost"
            size="sm"
            aria-label={`Deactivate ${account.nickname}`}
            onClick={() => setDeactivating(account)}
          >
            <Trash2 className="h-4 w-4" />
          </Button>
        ) : (
          <Button
            variant="outline"
            size="sm"
            disabled={updateAccount.isPending}
            onClick={() => reactivate(account)}
          >
            Reactivate
          </Button>
        )}
      </div>
    </div>
  );

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between">
          <CardTitle>Accounts</CardTitle>
          <Button onClick={() => setEditing(null)}>
            <Plus className="h-4 w-4 mr-2" />
            Add Account
          </Button>
        </div>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <div className="space-y-4">
            {[...Array(3)].map((_, i) => (
              <div key={i} className="h-16 bg-gray-200 dark:bg-gray-700 rounded animate-pulse" />
            ))}
          </div>
        ) : error ? (
          <p role="alert" className="text-sm text-red-600 dark:text-red-400">
            Could not load accounts: {error.message}
          </p>
        ) : (
          <div className="space-y-6">
            {active.length === 0 ? (
              <div className="text-center py-8 text-gray-500">No active accounts.</div>
            ) : (
              <div className="space-y-3">{active.map(renderAccount)}</div>
            )}
            {inactive.length > 0 && (
              <div className="space-y-3 border-t pt-4">
                <h2 className="text-sm font-medium text-muted-foreground">Inactive accounts</h2>
                <div className="space-y-3 opacity-70">{inactive.map(renderAccount)}</div>
              </div>
            )}
          </div>
        )}
      </CardContent>

      {editing !== undefined && (
        <AccountFormDialog account={editing} onClose={() => setEditing(undefined)} />
      )}

      <ConfirmationDialog
        open={deactivating !== null}
        onOpenChange={(open) => !open && setDeactivating(null)}
        title="Deactivate account"
        description={`Deactivate "${deactivating?.nickname}"? It will no longer be processed. Its transactions are kept, and you can reactivate it later.`}
        confirmText="Deactivate"
        variant="destructive"
        onConfirm={() => deactivating && deactivateAccount.mutate(deactivating.id)}
      />
    </Card>
  );
}
