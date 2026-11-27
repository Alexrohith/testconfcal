import Image from "next/image";
import GoogleSignInButton from "@/components/auth/GoogleSignInButton";
import { getSafeRedirectPath } from "@/src/lib/auth/redirect";

export default async function LoginPage({ searchParams }: {
  searchParams: Promise<{ error?: string | string[]; next?: string | string[] }>;
}) {
  const { error, next } = await searchParams;
  const destination = getSafeRedirectPath(typeof next === "string" ? next : null);
  const authError = typeof error === "string" ? error : undefined;

  return (
    <main className="page-main login-page">
      <div className="content-width login-layout">
        <section className="login-content" aria-labelledby="login-title">
          <Image
            className="login-logo"
            src="/confcal-logo.svg"
            alt="CONFCal"
            width={44}
            height={44}
            priority
          />
          <div className="eyebrow">Your research, in focus</div>
          <h1 id="login-title">Sign in to CONFCal</h1>
          <p>Continue with your Google account to access your conferences, calendar, and research tools.</p>
          <GoogleSignInButton
            destination={destination}
            callbackError={authError === "oauth" || authError === "session" ? authError : undefined}
          />
          <p className="login-privacy-note">Secure sign-in powered by Google and Supabase.</p>
        </section>
      </div>
    </main>
  );
}