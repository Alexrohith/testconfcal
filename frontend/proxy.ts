import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";
import { getSupabaseConfig } from "@/src/lib/supabase/config";

export async function proxy(request: NextRequest) {
  let response = NextResponse.next({ request });
  let authResponseHeaders: Record<string, string> = {};
  const { url, anonKey } = getSupabaseConfig();
  const supabase = createServerClient(url, anonKey, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet, headers) {
        cookiesToSet.forEach(({ name, value }) => request.cookies.set(name, value));
        response = NextResponse.next({ request });
        cookiesToSet.forEach(({ name, value, options }) => {
          response.cookies.set(name, value, options);
        });
        authResponseHeaders = headers;
        Object.entries(headers).forEach(([name, value]) => response.headers.set(name, value));
      },
    },
  });

  const { data: { user }, error } = await supabase.auth.getUser();
  const pathname = request.nextUrl.pathname;
  const isPublicRoute = pathname === "/"
    || pathname === "/login"
    || pathname === "/auth/callback"
    || pathname === "/email/unsubscribe"
    || pathname === "/api/email-unsubscribe";

  if (!isPublicRoute && !user) {
    const destination = `${pathname}${request.nextUrl.search}`;
    const hasAuthCookie = request.cookies.getAll().some(({ name }) => (
      name.startsWith("sb-") && name.includes("-auth-token")
    ));
    const loginUrl = request.nextUrl.clone();
    loginUrl.pathname = "/login";
    loginUrl.search = "";
    loginUrl.searchParams.set("next", destination);
    if (error && hasAuthCookie) loginUrl.searchParams.set("error", "session");

    const redirectResponse = NextResponse.redirect(loginUrl);
    response.cookies.getAll().forEach((cookie) => redirectResponse.cookies.set(cookie));
    Object.entries(authResponseHeaders).forEach(([name, value]) => {
      redirectResponse.headers.set(name, value);
    });
    redirectResponse.headers.set("Cache-Control", "private, no-store");
    return redirectResponse;
  }

  if (!isPublicRoute) response.headers.set("Cache-Control", "private, no-store");
  if (pathname === "/email/unsubscribe" || pathname === "/api/email-unsubscribe") {
    response.headers.set("Cache-Control", "no-store");
    response.headers.set("Referrer-Policy", "no-referrer");
  }
  return response;
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp)$).*)"],
};