"use client";

import { Suspense } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { MainLayout } from "@/components/layout/main-layout";
import { AccountsManager } from "@/components/settings/accounts-manager";
import { CategoriesManager } from "@/components/settings/categories-manager";
import { GmailConnectionSettings } from "@/components/settings/gmail-connection";
import { ModelSettingsPanel } from "@/components/settings/model-settings";
import { TagsManager } from "@/components/settings/tags-manager";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

const TABS = ["categories", "tags", "accounts", "gmail", "models"];

function SettingsTabs() {
  const router = useRouter();
  const requested = useSearchParams().get("tab");
  const tab = requested && TABS.includes(requested) ? requested : "categories";

  return (
    <Tabs
      value={tab}
      onValueChange={(value) => router.replace(`/settings?tab=${value}`, { scroll: false })}
      className="w-full"
    >
      <TabsList className="grid w-full h-auto grid-cols-3 sm:grid-cols-5">
        <TabsTrigger value="categories">Categories</TabsTrigger>
        <TabsTrigger value="tags">Tags</TabsTrigger>
        <TabsTrigger value="accounts">Accounts</TabsTrigger>
        <TabsTrigger value="gmail">Gmail</TabsTrigger>
        <TabsTrigger value="models">Models</TabsTrigger>
      </TabsList>
      <TabsContent value="categories" className="space-y-4">
        <CategoriesManager />
      </TabsContent>
      <TabsContent value="tags" className="space-y-4">
        <TagsManager />
      </TabsContent>
      <TabsContent value="accounts" className="space-y-4">
        <AccountsManager />
      </TabsContent>
      <TabsContent value="gmail" className="space-y-4">
        <GmailConnectionSettings />
      </TabsContent>
      <TabsContent value="models" className="space-y-4">
        <ModelSettingsPanel />
      </TabsContent>
    </Tabs>
  );
}

export default function SettingsPage() {
  return (
    <MainLayout>
      <div className="space-y-6">
        <div>
          <h1 className="text-3xl font-bold text-gray-900 dark:text-white">Settings</h1>
          <p className="text-gray-600 dark:text-gray-300 mt-2">
            Manage categories, tags, accounts, Gmail, models, and application preferences
          </p>
        </div>

        <Suspense>
          <SettingsTabs />
        </Suspense>
      </div>
    </MainLayout>
  );
}
