"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useReducer, useRef, useState } from "react";
import {
  ApiRequestError,
  getEmailPreferences,
  updateEmailPreferences,
} from "@/src/lib/api";
import {
  emailPreferencesPageReducer,
  initialEmailPreferencesPageState,
} from "@/src/lib/email-preferences-state";
import { createClient } from "@/src/lib/supabase/client";
import type { EmailPreferences } from "@/src/types/api";

type AuthState =
  | { status: "checking" }
  | { status: "ready"; accessToken: string | null }
  | { status: "error" };

const settings = [
  {
    key: "daily_deadline_digest_enabled",
    title: "Daily deadline digest",
    description:
      "A daily email with saved conferences whose paper deadlines are 7, 3, or 1 day away.",
    label: "Daily deadline digest email",
  },
  {
    key: "weekly_new_conference_digest_enabled",
    title: "Weekly new conference digest",
    description:
      "A weekly email highlighting conferences newly added to ConfCal during the previous week.",
    label: "Weekly new conference digest email",
  },
] as const satisfies ReadonlyArray<{
  key: keyof EmailPreferences;
  title: string;
  description: string;
  label: string;
}>;

function isAuthenticationError(error: unknown): boolean {
  return error instanceof ApiRequestError
    && (error.status === 401 || error.status === 403);
}

export default function EmailPreferencesSettings() {
  const [authState, setAuthState] = useState<AuthState>({ status: "checking" });
  const [state, dispatch] = useReducer(
    emailPreferencesPageReducer,
    initialEmailPreferencesPageState,
  );
  const [retry, setRetry] = useState(0);
  const accessTokenRef = useRef<string | null>(null);

  useLayoutEffect(() => {
    accessTokenRef.current = authState.status === "ready" ? authState.accessToken : null;
  }, [authState]);

  useEffect(() => {
    let active = true;
    let receivedAuthEvent = false;
    let unsubscribe = () => {};

    void Promise.resolve()
      .then(() => createClient())
      .then((supabase) => {
        if (!active) return null;
        const { data: { subscription } } = supabase.auth.onAuthStateChange(
          (_event, session) => {
            receivedAuthEvent = true;
            setAuthState({
              status: "ready",
              accessToken: session?.access_token ?? null,
            });
          },
        );
        unsubscribe = () => subscription.unsubscribe();
        return supabase.auth.getSession();
      })
      .then((result) => {
        if (!active || !result || receivedAuthEvent) return;
        setAuthState(
          result.error
            ? { status: "error" }
            : {
                status: "ready",
                accessToken: result.data.session?.access_token ?? null,
              },
        );
      })
      .catch(() => {
        if (active && !receivedAuthEvent) setAuthState({ status: "error" });
      });

    return () => {
      active = false;
      unsubscribe();
    };
  }, []);

  useEffect(() => {
    if (authState.status === "checking") return;
    dispatch({ type: "loading" });

    if (authState.status === "error") {
      dispatch({
        type: "load_failed",
        message: "Your sign-in session could not be checked. Please try again.",
      });
      return;
    }
    if (!authState.accessToken) {
      dispatch({
        type: "load_failed",
        message: "Sign in to manage your email preferences.",
        authenticationError: true,
      });
      return;
    }

    const controller = new AbortController();
    const accessToken = authState.accessToken;
    getEmailPreferences(accessToken, controller.signal)
      .then((preferences) => {
        if (!controller.signal.aborted) {
          dispatch({ type: "loaded", preferences });
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        dispatch({
          type: "load_failed",
          message: isAuthenticationError(error)
            ? "Your session could not be verified. Please sign in again."
            : "Email preferences could not be loaded. Check your connection and try again.",
          authenticationError: isAuthenticationError(error),
        });
      });

    return () => controller.abort();
  }, [authState, retry]);

  async function savePreference(
    key: keyof EmailPreferences,
    enabled: boolean,
  ) {
    if (state.status !== "ready" || state.saving) return;
    const accessToken = authState.status === "ready" ? authState.accessToken : null;
    if (!accessToken) {
      dispatch({
        type: "save_failed",
        message: "Your session has ended. Please sign in again.",
        authenticationError: true,
      });
      return;
    }

    dispatch({ type: "save_started" });
    try {
      const preferences = await updateEmailPreferences(accessToken, { [key]: enabled });
      if (accessTokenRef.current !== accessToken) return;
      dispatch({ type: "save_succeeded", preferences });
    } catch (error: unknown) {
      if (accessTokenRef.current !== accessToken) return;
      dispatch({
        type: "save_failed",
        message: isAuthenticationError(error)
          ? "Your session could not be verified. Please sign in again."
          : "Your change could not be saved. Your previous setting is unchanged. Please try again.",
        authenticationError: isAuthenticationError(error),
      });
    }
  }

  return (
    <main className="page-main">
      <div className="content-width email-settings-content">
        <header className="page-heading">
          <div>
            <div className="eyebrow">Email preferences</div>
            <h1>Manage your digests</h1>
            <p>Choose which ConfCal email updates you want to receive.</p>
          </div>
        </header>

        {state.status === "loading" ? (
          <section className="email-preferences-loading" role="status" aria-busy="true">
            <span className="skeleton-line medium" />
            <span className="skeleton-line large" />
            <span className="skeleton-line medium" />
          </section>
        ) : state.status === "load_error" ? (
          <section className="state-panel email-preferences-error" role="alert">
            <h2>Preferences unavailable</h2>
            <p>{state.message}</p>
            {state.authenticationError ? (
              <Link
                className="button-primary"
                href="/login?next=%2Fsettings%2Femail"
              >
                Sign in
              </Link>
            ) : (
              <button
                className="button-primary"
                type="button"
                onClick={() => setRetry((value) => value + 1)}
              >
                Try again
              </button>
            )}
          </section>
        ) : (
          <>
            <div className="email-preference-list">
              {settings.map((setting) => {
                const checked = state.preferences[setting.key];
                return (
                  <section className="email-preference-card" key={setting.key}>
                    <div className="email-preference-copy">
                      <h2>{setting.title}</h2>
                      <p>{setting.description}</p>
                    </div>
                    <label className="email-preference-toggle">
                      <input
                        type="checkbox"
                        role="switch"
                        aria-label={setting.label}
                        aria-checked={checked}
                        checked={checked}
                        disabled={state.saving}
                        onChange={(event) => {
                          void savePreference(setting.key, event.currentTarget.checked);
                        }}
                      />
                      <span className="email-preference-track" aria-hidden="true">
                        <span />
                      </span>
                    </label>
                  </section>
                );
              })}
            </div>
            <div className="email-preferences-feedback" aria-live="polite">
              {state.feedback?.kind === "success" && (
                <p role="status">{state.feedback.message}</p>
              )}
              {state.feedback?.kind === "error" && (
                <p role="alert">
                  {state.feedback.message}{" "}
                  {state.feedback.authenticationError && (
                    <Link href="/login?next=%2Fsettings%2Femail">Sign in again</Link>
                  )}
                </p>
              )}
              {state.saving && <p role="status">Saving your email preferences…</p>}
            </div>
          </>
        )}
      </div>
    </main>
  );
}
