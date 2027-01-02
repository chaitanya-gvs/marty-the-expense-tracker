"use client";

import { useState, type FormEvent } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AlertTriangle } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ConfirmationDialog } from "@/components/ui/confirmation-dialog";
import { GmailAppPasswordForm } from "@/components/settings/gmail-app-password-form";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  useConnectGmail,
  useDisconnectGmail,
  useExchangeGmailRedirect,
  useGmailStatus,
  useSaveGmailClient,
} from "@/hooks/use-gmail-connection";
import type { GmailConnection, GmailSlot } from "@/lib/types";

const SLOTS: Record<GmailSlot, string> = {
  primary: "Primary account",
  secondary: "Secondary account",
};

const LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"];

/**
 * Google sends the browser to the redirect URI. When that is on localhost and
 * the app is open from elsewhere, the page will not load, and its address has
 * to be pasted back here.
 */
function needsPaste(redirectUri: string) {
  try {
    return (
      LOCAL_HOSTS.includes(new URL(redirectUri).hostname) &&
      !LOCAL_HOSTS.includes(window.location.hostname)
    );
  } catch {
    return false;
  }
}

/**
 * Whether the backend used up a sign-in link's state on this pasted address. A
 * malformed address, or one from another attempt, leaves the link working.
 */
function usesSignInLink(pasted: string, authUrl: string) {
  const query = (url: string) => new URLSearchParams(url.trim().split("#")[0].split("?")[1]);
  const sent = query(pasted);
  return (
    Boolean(sent.get("code") || sent.get("error")) &&
    sent.get("state") === query(authUrl).get("state")
  );
}

function ErrorText({ error }: { error: Error | null }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-600 dark:text-red-400">
      {error.message}
    </p>
  );
}

function ClientForm({
  configured,
  redirectUri,
  onSaved,
}: {
  configured: boolean;
  redirectUri: string;
  onSaved: () => void;
}) {
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const saveClient = useSaveGmailClient();

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    saveClient.mutate(
      { clientId, clientSecret },
      {
        onSuccess: () => {
          setClientId("");
          setClientSecret("");
          onSaved();
        },
      }
    );
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Google OAuth client</CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSubmit} className="space-y-4">
          <p className="text-sm text-muted-foreground">
            {configured
              ? "A client is configured. Fill in both fields only to replace it; a different client ID means connecting every account again."
              : "Create a “Web application” OAuth client in Google Cloud and enter it here. The setup steps are in docs/gmail-setup.md."}
          </p>
          <div className="space-y-1">
            <p className="text-sm font-medium">Authorized redirect URI to register</p>
            <code className="block select-all break-all rounded bg-muted px-2 py-1 text-sm">
              {redirectUri}
            </code>
          </div>
          <div className="space-y-2">
            <Label htmlFor="gmail-client-id">Client ID</Label>
            <Input
              id="gmail-client-id"
              value={clientId}
              onChange={(e) => setClientId(e.target.value)}
              autoComplete="off"
              required
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="gmail-client-secret">Client secret</Label>
            <Input
              id="gmail-client-secret"
              type="password"
              value={clientSecret}
              onChange={(e) => setClientSecret(e.target.value)}
              autoComplete="new-password"
              required
            />
          </div>
          <ErrorText error={saveClient.error} />
          <Button type="submit" disabled={saveClient.isPending}>
            {saveClient.isPending ? "Saving..." : "Save client"}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}

function PasteRedirectForm({
  onSettled,
}: {
  onSettled: (address: string, connected: boolean) => void;
}) {
  const [address, setAddress] = useState("");
  const exchange = useExchangeGmailRedirect();

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    exchange.mutate(address, {
      onSuccess: () => setAddress(""),
      onSettled: (data) => onSettled(address, data !== undefined),
    });
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-2 border-t pt-4">
      <Label htmlFor="gmail-redirect-address">
        Paste the address your browser ended up on
      </Label>
      <p className="text-xs text-muted-foreground">
        After you approve access, Google sends you to a localhost page that will not load. Copy the
        whole address from the address bar and paste it here within 10 minutes.
      </p>
      <div className="flex gap-2">
        <Input
          id="gmail-redirect-address"
          value={address}
          onChange={(e) => setAddress(e.target.value)}
          autoComplete="off"
          required
        />
        <Button type="submit" disabled={exchange.isPending}>
          {exchange.isPending ? "Connecting..." : "Finish connecting"}
        </Button>
      </div>
      <ErrorText error={exchange.error} />
    </form>
  );
}

export function GmailConnectionSettings() {
  const router = useRouter();
  // Set by the backend when Google sends the browser back.
  const result = useSearchParams().get("result");
  const { data: status, isLoading, error } = useGmailStatus();
  const connect = useConnectGmail();
  const disconnect = useDisconnectGmail();
  const [disconnecting, setDisconnecting] = useState<GmailSlot | null>(null);
  // Connected accounts whose form the user opened.
  const [changing, setChanging] = useState<Partial<Record<GmailSlot, boolean>>>({});

  if (isLoading) {
    return <div className="h-32 bg-gray-200 dark:bg-gray-700 rounded animate-pulse" />;
  }
  if (!status) {
    return (
      <p role="alert" className="text-sm text-red-600 dark:text-red-400">
        Could not load the Gmail settings: {error?.message}
      </p>
    );
  }

  const paste = needsPaste(status.redirect_uri);
  const usesGoogle = status.connections.some((connection) => connection.method === "oauth");

  // The banner describes the last sign-in; drop it once something else happens.
  const clearResult = () => {
    if (result) router.replace("/settings?tab=gmail", { scroll: false });
  };

  const startConnect = (slot: GmailSlot) => {
    clearResult();
    connect.mutate(slot, {
      // When the address has to be pasted back, this page stays open and
      // Google opens from a link instead.
      onSuccess: ({ auth_url }) => {
        if (!paste) window.location.assign(auth_url);
      },
    });
  };

  const renderConnection = (connection: GmailConnection) => {
    const { slot, source, method } = connection;
    const appPassword = method === "app_password";
    const rejected = connection.status === "needs_reconnect";
    const showForm =
      !connection.connected || Boolean(changing[slot]) || (appPassword && rejected);
    return (
      <div
        key={slot}
        className="border border-gray-200 dark:border-gray-700 rounded-lg p-4 space-y-2"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-medium">{SLOTS[slot]}</h3>
              {source === "env" && (
                <Badge variant="outline" className="text-xs">Configured in .env</Badge>
              )}
              {source === "app" && (
                <Badge variant="outline" className="text-xs">
                  {appPassword ? "App password" : "Google sign-in"}
                </Badge>
              )}
            </div>
            <p className="text-sm text-muted-foreground break-words">
              {connection.email ?? (connection.connected ? "Connected" : "Not connected")}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {method === "oauth" && (
              <Button
                variant="outline"
                size="sm"
                disabled={!status.client_configured || connect.isPending}
                onClick={() => startConnect(slot)}
              >
                Reconnect
              </Button>
            )}
            {connection.connected && !(appPassword && rejected) && (
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={showForm}
                onClick={() => setChanging((open) => ({ ...open, [slot]: !open[slot] }))}
              >
                {changing[slot] ? "Cancel" : appPassword ? "Change" : "Use an app password"}
              </Button>
            )}
            {source === "app" && (
              <Button variant="ghost" size="sm" onClick={() => setDisconnecting(slot)}>
                Disconnect
              </Button>
            )}
          </div>
        </div>
        {rejected && (
          <p role="alert" className="flex items-start gap-2 text-sm text-amber-700 dark:text-amber-400">
            <AlertTriangle className="h-4 w-4 flex-shrink-0 mt-0.5" />
            <span className="break-words min-w-0">
              {appPassword
                ? "Enter a new app password: Gmail no longer accepts this one."
                : "Reconnect this account: Gmail no longer accepts its sign-in."}
              {connection.error && ` (${connection.error})`}
            </span>
          </p>
        )}
        {showForm && (
          <div className="space-y-3 pt-2">
            <GmailAppPasswordForm
              slot={slot}
              currentEmail={connection.email}
              onSaved={() => {
                clearResult();
                connect.reset();
                setChanging((open) => ({ ...open, [slot]: false }));
              }}
            />
            {method !== "oauth" && (
              <div className="flex flex-wrap items-center gap-2 border-t pt-3">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!status.client_configured || connect.isPending}
                  onClick={() => startConnect(slot)}
                >
                  Or sign in with Google
                </Button>
                {!status.client_configured && (
                  <span className="text-xs text-muted-foreground">
                    Needs the Google sign-in setup below.
                  </span>
                )}
              </div>
            )}
          </div>
        )}
        {paste && connect.variables === slot && connect.data && (
          <a
            href={connect.data.auth_url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-block text-sm font-medium underline"
          >
            Open Google sign-in (new tab)
          </a>
        )}
        {connect.variables === slot && <ErrorText error={connect.error} />}
      </div>
    );
  };

  return (
    <>
      {result === "connected" && (
        <p role="status" className="text-sm text-green-700 dark:text-green-400">
          Gmail connected.
        </p>
      )}
      {result === "error" && (
        <p role="alert" className="text-sm text-red-600 dark:text-red-400">
          Gmail was not connected. Try again, and allow read access when Google asks.
        </p>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Gmail accounts</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-sm text-muted-foreground">
            Statements are read from these accounts. Marty only reads mail.
          </p>
          {status.connections.map(renderConnection)}
          {paste && status.client_configured && (
            <PasteRedirectForm
              onSettled={(address, connected) => {
                // Drop the sign-in link only once it is used up.
                if (connected || (connect.data && usesSignInLink(address, connect.data.auth_url))) {
                  connect.reset();
                }
                clearResult();
              }}
            />
          )}
        </CardContent>
      </Card>

      <details open={usesGoogle}>
        <summary className="cursor-pointer text-sm font-medium">Google sign-in setup</summary>
        <div className="pt-3">
          <ClientForm
            configured={status.client_configured}
            redirectUri={status.redirect_uri}
            // A link already shown was made for the previous client.
            onSaved={connect.reset}
          />
        </div>
      </details>

      <ConfirmationDialog
        open={disconnecting !== null}
        onOpenChange={(open) => !open && setDisconnecting(null)}
        title="Disconnect Gmail"
        description="Forget this connection? Any credentials in .env for this account apply again."
        confirmText="Disconnect"
        variant="destructive"
        onConfirm={() => {
          if (!disconnecting) return;
          clearResult();
          disconnect.mutate(disconnecting);
        }}
      />
    </>
  );
}
