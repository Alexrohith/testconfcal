import { NextResponse, type NextRequest } from "next/server";
import { createClient } from "@/src/lib/supabase/server";
import { getSafeRedirectPath } from "@/src/lib/auth/redirect";

export async function GET(request: NextRequest) {
  const { searchParams } = new URL(request.url);
  const code = searchParams.get("code");
  const destination = getSafeRedirectPath(searchParams.get("next"));

  function redirectToLogin() {
    const loginUrl = new URL("/login", request.url);
    loginUrl.searchParams.set("error", "oauth");
    loginUrl.searchParams.set("next", destination);
    return NextResponse.redirect(loginUrl);
  }

  if (!code || searchParams.has("error")) {
    return redirectToLogin();
  }

  try {
    const supabase = await createClient();
    const { error } = await supabase.auth.exchangeCodeForSession(code);

    if (error) {
      return redirectToLogin();
    }

    return NextResponse.redirect(new URL(destination, request.url));
  } catch {
    return redirectToLogin();
  }
}