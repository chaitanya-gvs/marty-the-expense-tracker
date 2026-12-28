"use client";

import { useId, useState, type FormEvent } from "react";
import { ModelField, PROVIDER_IDS, PROVIDERS } from "@/components/settings/model-settings";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmationDialog } from "@/components/ui/confirmation-dialog";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  useAcceptHeldStatement,
  useHeldStatements,
  useReextractHeldStatement,
} from "@/hooks/use-held-statements";
import { useModelSettings } from "@/hooks/use-model-settings";
import { formatCurrency, formatDate } from "@/lib/format-utils";
import type { ConnectionProvider, HeldRow, HeldStatement, ModelChoice } from "@/lib/types";
import { cn } from "@/lib/utils";

const REASONS: Record<string, string> = {
  matched: "The extracted rows add up, but not all rows are saved yet.",
  mismatch: "The extracted rows do not add up to the totals printed on the statement.",
  no_totals: "The printed totals could not be read, so the rows could not be checked.",
  parse_failed: "The extraction gave no usable rows. Extract the statement again.",
};

const SKIP_REASONS: Record<string, string> = {
  null_date: "No date",
  null_description: "No description",
  zero_amount: "No amount",
};

const SETTINGS_MODEL = "settings";

function amountText(amount: string | null) {
  if (amount === null) return "Unknown";
  const value = Number(amount);
  return `${value < 0 ? "−" : ""}${formatCurrency(Math.abs(value))}`;
}

function monthText(month: string | null) {
  if (!month) return "Unknown month";
  return new Date(`${month}-01T00:00:00`).toLocaleDateString("en-IN", {
    month: "long",
    year: "numeric",
  });
}

function sourceText({ provider, model, cost_usd }: HeldStatement) {
  const name = provider ? (PROVIDERS[provider as ConnectionProvider] ?? provider) : "Unknown model";
  const cost = cost_usd === null ? "cost unknown" : `cost $${cost_usd.toFixed(4)}`;
  return [name, model, cost].filter(Boolean).join(" · ");
}

const rowCount = (count: number) => `${count} ${count === 1 ? "row" : "rows"}`;

function acceptText(statement: HeldStatement) {
  const { account, month, saved_count, unsaved_count } = statement;
  const parts = [
    `Save ${rowCount(saved_count)} from ${account}, ${monthText(month)}, although they were not confirmed by the printed totals?`,
    "Rows already saved from an email alert are not added twice. A row that matches several email alerts goes to the review queue instead.",
  ];
  if (unsaved_count > 0) {
    parts.push(
      `${rowCount(unsaved_count)} will not be saved, because the date, description or amount is missing.`
    );
  }
  return parts.join(" ");
}

function difference(printed: string | null, extracted: string | null) {
  if (printed === null || extracted === null) return null;
  return (Number(printed) - Number(extracted)).toFixed(2);
}

/** Each side has its own difference: a missing debit and credit can cancel out in the net. */
function Totals({ statement }: { statement: HeldStatement }) {
  const lines = [
    ["Debits", statement.printed_debits, statement.extracted_debits],
    ["Credits", statement.printed_credits, statement.extracted_credits],
    ["Net", statement.printed_change, statement.extracted_change],
  ] as const;

  return (
    <Table className="max-w-xl">
      <TableHeader>
        <TableRow>
          <TableHead>Total</TableHead>
          <TableHead className="text-right">Printed</TableHead>
          <TableHead className="text-right">Extracted</TableHead>
          <TableHead className="text-right">Difference</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {lines.map(([label, printed, extracted]) => (
          <TableRow key={label}>
            <TableCell>{label}</TableCell>
            <TableCell className="text-right tabular-nums">{amountText(printed)}</TableCell>
            <TableCell className="text-right tabular-nums">{amountText(extracted)}</TableCell>
            <TableCell className="text-right font-medium tabular-nums">
              {amountText(difference(printed, extracted))}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function Row({ row }: { row: HeldRow }) {
  if (row.skip_reason) {
    return (
      <TableRow className="text-muted-foreground">
        <TableCell>
          <Badge variant="outline">{SKIP_REASONS[row.skip_reason] ?? "Unusable"}</Badge>
        </TableCell>
        <TableCell className="whitespace-normal break-words">{row.description}</TableCell>
        <TableCell className="text-right">Not saved</TableCell>
      </TableRow>
    );
  }
  return (
    <TableRow>
      <TableCell>{row.date && formatDate(row.date)}</TableCell>
      <TableCell className="whitespace-normal break-words">{row.description}</TableCell>
      <TableCell
        className={cn(
          "text-right tabular-nums",
          row.direction === "debit"
            ? "text-red-600 dark:text-red-400"
            : "text-green-700 dark:text-green-400"
        )}
      >
        {row.direction === "debit" ? "−" : "+"}
        {formatCurrency(row.amount)}
      </TableCell>
    </TableRow>
  );
}

function Rows({ statement }: { statement: HeldStatement }) {
  if (!statement.rows) {
    return (
      <p className="text-sm text-muted-foreground">
        The extracted rows could not be loaded, so this statement cannot be accepted now.
      </p>
    );
  }
  return (
    <details>
      <summary className="cursor-pointer text-sm font-medium">
        {rowCount(statement.rows.length)} extracted
        {statement.unsaved_count > 0 && `, ${statement.unsaved_count} cannot be saved`}
      </summary>
      <div className="mt-2 max-h-96 overflow-y-auto">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Date</TableHead>
              <TableHead>Description</TableHead>
              <TableHead className="text-right">Amount</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {statement.rows.map((row, index) => (
              <Row key={index} row={row} />
            ))}
          </TableBody>
        </Table>
      </div>
    </details>
  );
}

/** Chooses what to extract with, and says that it costs money. Mount it only while open. */
function ReextractDialog({
  statement,
  onClose,
  onConfirm,
}: {
  statement: HeldStatement;
  onClose: () => void;
  onConfirm: (choice: ModelChoice | null) => void;
}) {
  const id = useId();
  const { data: settings } = useModelSettings();
  const [provider, setProvider] = useState<ConnectionProvider | null>(null);
  const [model, setModel] = useState("");

  const current = settings?.resolved.statement_extraction;
  const currentText = current?.provider
    ? [PROVIDERS[current.provider], current.model].filter(Boolean).join(" ")
    : "none set up";
  const takesModel = provider !== null && provider !== "landingai";
  const incomplete = takesModel ? !model.trim() : provider === null && current?.configured === false;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    onConfirm(provider && { provider, model: takesModel ? model.trim() : null });
    onClose();
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <form onSubmit={handleSubmit} className="space-y-4">
          <DialogHeader>
            <DialogTitle>Extract again</DialogTitle>
            <DialogDescription>
              Sends {statement.account}, {monthText(statement.month)}, to the model once more. The
              provider charges for this. If the new rows add up, they are saved.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            <Label htmlFor={id}>Extract with</Label>
            <Select
              value={provider ?? SETTINGS_MODEL}
              onValueChange={(value) => {
                const next = value === SETTINGS_MODEL ? null : (value as ConnectionProvider);
                setProvider(next);
                setModel(next === "custom" ? (settings?.connections.custom.model ?? "") : "");
              }}
            >
              <SelectTrigger id={id} className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={SETTINGS_MODEL}>Model in Settings ({currentText})</SelectItem>
                {PROVIDER_IDS.filter((p) => settings?.connections[p].set).map((p) => (
                  <SelectItem key={p} value={p}>
                    {PROVIDERS[p]}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          {takesModel && (
            <ModelField label="Model" provider={provider} value={model} onChange={setModel} />
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={incomplete}>
              Extract again
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function HeldStatementCard({ statement }: { statement: HeldStatement }) {
  const [accepting, setAccepting] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const accept = useAcceptHeldStatement();
  const reextract = useReextractHeldStatement();

  const extracting = statement.in_progress === "reextract" || reextract.isPending;
  const saving = statement.in_progress === "accept" || accept.isPending;
  const busy = extracting || saving;
  // The model's reply held no table, so there is nothing to show or accept.
  const empty = statement.reason === "parse_failed" && statement.rows?.length === 0;
  const failure = accept.error ?? reextract.error;
  const error = busy ? null : (failure?.message ?? statement.last_error);

  return (
    <div className="rounded-lg border bg-card p-4 space-y-4">
      <div className="space-y-1">
        <h3 className="font-medium break-words">
          {statement.account}, {monthText(statement.month)}
        </h3>
        <p className="text-sm">
          {statement.held || statement.reason === "matched"
            ? (REASONS[statement.reason ?? ""] ?? "This statement could not be checked.")
            : "You accepted this statement, but not all rows are saved yet."}
        </p>
        <p className="text-xs text-muted-foreground break-words">
          Extracted with {sourceText(statement)}
        </p>
      </div>

      {!empty && (
        <>
          <Totals statement={statement} />
          <Rows statement={statement} />
        </>
      )}

      {error && (
        <p role="alert" className="text-sm text-red-600 dark:text-red-400 break-words">
          {error}
        </p>
      )}
      {extracting && (
        <p role="status" className="text-sm text-muted-foreground">
          Extracting again. This can take a few minutes, and you can leave this page.
        </p>
      )}

      {statement.held && (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            disabled={busy || !statement.can_reextract}
            onClick={() => setChoosing(true)}
          >
            {extracting ? "Extracting..." : "Extract again"}
          </Button>
          {statement.reason !== "parse_failed" && (
            <Button
              size="sm"
              variant="outline"
              disabled={busy || !statement.can_accept}
              onClick={() => setAccepting(true)}
            >
              {saving ? "Saving..." : "Accept anyway"}
            </Button>
          )}
          {!statement.can_reextract && (
            <p className="text-xs text-muted-foreground">
              The next workflow run stores the PDF. After that it can be extracted again.
            </p>
          )}
        </div>
      )}

      <ConfirmationDialog
        open={accepting}
        onOpenChange={setAccepting}
        title="Accept anyway"
        description={acceptText(statement)}
        confirmText={`Save ${rowCount(statement.saved_count)}`}
        onConfirm={() => {
          reextract.reset();
          accept.mutate({ id: statement.id, updatedAt: statement.updated_at });
        }}
      />
      {choosing && (
        <ReextractDialog
          statement={statement}
          onClose={() => setChoosing(false)}
          onConfirm={(choice) => {
            accept.reset();
            reextract.mutate({ id: statement.id, choice });
          }}
        />
      )}
    </div>
  );
}

/** Statements whose rows were not saved. Shows nothing when there are none. */
export function HeldStatements() {
  const { data: statements, error } = useHeldStatements();

  if (!statements) {
    return error ? (
      <p role="alert" className="text-sm text-red-600 dark:text-red-400">
        Could not load held statements: {error.message}
      </p>
    ) : null;
  }
  if (statements.length === 0) return null;

  return (
    <section className="space-y-4" aria-labelledby="held-statements">
      <div className="flex items-center gap-2">
        <h2 id="held-statements" className="text-sm font-medium">
          Held statements
        </h2>
        <Badge variant="destructive">{statements.length}</Badge>
      </div>
      <p className="text-sm text-muted-foreground">
        Not all rows are saved yet. Extract a statement again, or accept it as it is.
      </p>
      {statements.map((statement) => (
        <HeldStatementCard key={statement.id} statement={statement} />
      ))}
    </section>
  );
}
