"use client";

import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useSaveGmailAppPassword } from "@/hooks/use-gmail-connection";
import type { GmailSlot } from "@/lib/types";

export function GmailAppPasswordForm({
  slot,
  currentEmail,
  onSaved,
}: {
  slot: GmailSlot;
  currentEmail: string | null;
  onSaved: () => void;
}) {
  const [email, setEmail] = useState(currentEmail ?? "");
  const [password, setPassword] = useState("");
  const save = useSaveGmailAppPassword();

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate(
      { slot, email, password },
      {
        onSuccess: () => {
          setPassword("");
          save.reset(); // the mutation would otherwise keep the password
          onSaved();
        },
      }
    );
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-2">
          <Label htmlFor={`gmail-${slot}-email`}>Gmail address</Label>
          <Input
            id={`gmail-${slot}-email`}
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="off"
            required
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`gmail-${slot}-password`}>App password</Label>
          <Input
            id={`gmail-${slot}-password`}
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="new-password"
            required
          />
        </div>
      </div>
      <p className="text-xs text-muted-foreground">
        An app password gives full access to this mailbox. Marty only reads mail. You can revoke it
        in your Google account at any time.{" "}
        <a
          href="https://myaccount.google.com/apppasswords"
          target="_blank"
          rel="noopener noreferrer"
          className="underline"
        >
          Create an app password
        </a>
      </p>
      {save.error && (
        <p role="alert" className="text-sm text-red-600 dark:text-red-400">
          {save.error.message}
        </p>
      )}
      <Button type="submit" size="sm" disabled={save.isPending}>
        {save.isPending ? "Signing in..." : "Connect"}
      </Button>
    </form>
  );
}
