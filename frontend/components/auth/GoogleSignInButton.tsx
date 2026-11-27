"use client";

import { useState } from "react";
import { createClient } from "@/src/lib/supabase/client";
import { getSafeRedirectPath } from "@/src/lib/auth/redirect";

export default function GoogleSignInButton({
  destination,
  callbackError,
}: {
  destination: string;
  callbackError?: string;
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function signIn() {
    if (loading) return;

    setLoading(true);
    setError("");

    try {
      const supabase = createClient();
      const callbackUrl = new URL("/auth/callback", window.location.origin);
      callbackUrl.searchParams.set(
        "next",
        getSafeRedirectPath(destination),
      );
      const { error: authError } = await supabase.auth.signInWithOAuth({
        provider: "google",
        options: {
          redirectTo: callbackUrl.toString(),
        },
      });

      if (authError) {
        setError("Google sign-in could not be started. Please try again.");
        setLoading(false);
      }
    } catch {
      setError("Google sign-in could not be started. Please try again.");
      setLoading(false);
    }
  }

  return (
    <div className="auth-action">
      {callbackError === "oauth" && <p className="auth-error" role="alert">Google sign-in was cancelled or could not be completed. Please try again.</p>}
      {callbackError === "session" && <p className="auth-error" role="alert">Your session could not be verified. Please sign in again.</p>}
      {error && <p className="auth-error" role="alert">{error}</p>}
      <button className="button-primary google-sign-in" type="button" onClick={signIn} disabled={loading}>
        {loading ? "Connecting to Google..." : "Continue with Google"}
      </button>
    </div>
  );
}