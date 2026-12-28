"use client";

import { HeldStatements } from "./held-statements";
import { StatementReviewQueue } from "./statement-review-queue";

export function ReviewQueue() {
  return (
    <div className="space-y-8">
      <HeldStatements />
      <StatementReviewQueue />
    </div>
  );
}
