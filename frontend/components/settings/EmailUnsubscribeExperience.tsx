"use client";

import Link from "next/link";
import { useState } from "react";
import { postEmailUnsubscribe } from "@/src/lib/api";
import type { EmailUnsubscribeStatus } from "@/src/types/api";

type UnsubscribeState =
  | { status: "confirm" }
  | { status: "submitting" }
  | { status: EmailUnsubscribeStatus }
  | { status: "error" };

interface EmailUnsubscribeExperienceProps {
  token: string | null;
}

const messages: Record<
  EmailUnsubscribeStatus,
  { title: string; description: string }
> = {
  unsubscribed: {
    title: "You’re unsubscribed",
    description: "This ConfCal email digest has been turned off.",
  },
  already_unsubscribed: {
    title: "Already unsubscribed",
    description: "This ConfCal email digest was already turned off.",
  },
  expired_or_invalid: {
    title: "Link expired or invalid",
    description: "This unsubscribe link is no longer valid.",
  },
};

export default function EmailUnsubscribeExperience({
  token,
}: EmailUnsubscribeExperienceProps) {
  const [state, setState] = useState<UnsubscribeState>(
    token ? { status: "confirm" } : { status: "expired_or_invalid" },
  );

  async function confirmUnsubscribe() {
    if (!token || state.status === "submitting") return;
    setState({ status: "submitting" });
    try {
      const result = await postEmailUnsubscribe(token);
      setState({ status: result.status });
    } catch {
      setState({ status: "error" });
    }
  }

  const result = state.status in messages
    ? messages[state.status as EmailUnsubscribeStatus]
    : null;

  return (
    <main className="page-main">
      <div className="content-width email-unsubscribe-content">
        <section className="email-unsubscribe-card">
          <div className="eyebrow">ConfCal email preferences</div>
          {state.status === "confirm" || state.status === "submitting" ? (
            <>
              <h1>Unsubscribe from this digest?</h1>
              <p>
                Confirm to stop receiving this email digest. Your other ConfCal
                email preference will not be changed.
              </p>
              <button
                className="button-primary"
                type="button"
                onClick={() => void confirmUnsubscribe()}
                disabled={state.status === "submitting"}
              >
                {state.status === "submitting" ? "Unsubscribing…" : "Confirm unsubscribe"}
              </button>
            </>
          ) : state.status === "error" ? (
            <>
              <h1>We couldn’t complete that request</h1>
              <p>There was a temporary problem. Please try again.</p>
              <button
                className="button-primary"
                type="button"
                onClick={() => setState({ status: "confirm" })}
              >
                Try again
              </button>
            </>
          ) : (
            <>
              <h1>{result?.title}</h1>
              <p>{result?.description}</p>
            </>
          )}
          <Link className="email-unsubscribe-settings-link" href="/settings/email">
            Manage email preferences
          </Link>
        </section>
      </div>
    </main>
  );
}
