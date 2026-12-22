/**
 * middleware.ts
 *
 * Runs on every request to enforce authentication.
 *
 * - /api/v1/* is forwarded to the FastAPI backend, with the logged-in user's
 *   identity attached (see forwardToBackend).
 * - Unauthenticated users are redirected to /login.
 * - Already-authenticated users visiting /login are redirected to /.
 * - /api/auth/* is excluded so NextAuth's own route handler can respond.
 * - /widget is publicly accessible (no auth) and includes frame-ancestors
 *   CSP so it can be embedded in allowed origins.
 */
import { auth } from "./auth";
import { NextResponse, type NextRequest } from "next/server";

/**
 * Origins allowed to embed the /widget route in an iframe.
 * "*" means any origin can embed it (open).  In production, replace with
 * specific origins like "https://example.com https://app.example.com".
 *
 * Set via the WIDGET_ALLOWED_ORIGINS env var (space-separated list of origins).
 */
const ALLOWED_ORIGINS = process.env.WIDGET_ALLOWED_ORIGINS ?? "*";

/** The FastAPI backend URL and the secret shared with it (server-side only). */
const BACKEND_URL = process.env.BACKEND_URL ?? "http://localhost:8000";
const ADMIN_SECRET = process.env.INTERNAL_ADMIN_SECRET ?? "";

/**
 * Forward a browser request to FastAPI.
 *
 * FastAPI trusts the X-User-Id header only together with the shared secret, and
 * both are set here, on the server.  Whatever the browser sent under the same
 * names is dropped first, so a user cannot claim to be somebody else.
 */
function forwardToBackend(req: NextRequest, userId: string | undefined) {
  const { pathname, search } = req.nextUrl;
  const headers = new Headers(req.headers);
  headers.delete("authorization");
  headers.delete("x-user-id");
  headers.delete("cookie");

  if (userId) {
    headers.delete("x-widget-key");
    headers.set("authorization", `Bearer ${ADMIN_SECRET}`);
    headers.set("x-user-id", userId);
  } else if (!(pathname === "/api/v1/chat" && headers.has("x-widget-key"))) {
    // The public /widget page may chat with its API key.  Nothing else is open.
    return NextResponse.json({ detail: "Login required." }, { status: 401 });
  }

  return NextResponse.rewrite(new URL(pathname + search, BACKEND_URL), {
    request: { headers },
  });
}

export default auth((req) => {
  const isLoggedIn = !!req.auth;
  const { pathname } = req.nextUrl;

  if (pathname.startsWith("/api/v1/")) {
    return forwardToBackend(req, req.auth?.user?.id);
  }

  // Let NextAuth handle its own API routes without interference.
  if (pathname.startsWith("/api/auth")) return NextResponse.next();

  // Widget route: no auth required, and allow iframe embedding.
  if (pathname.startsWith("/widget")) {
    const response = NextResponse.next();

    // frame-ancestors controls which origins can embed this page in an iframe.
    // Unlike X-Frame-Options it supports multiple origins and wildcards.
    const frameAncestors =
      ALLOWED_ORIGINS === "*" ? "'self' *" : `'self' ${ALLOWED_ORIGINS}`;
    response.headers.set(
      "Content-Security-Policy",
      `frame-ancestors ${frameAncestors}`,
    );
    // Remove the default X-Frame-Options header that some frameworks add,
    // because it would conflict with the CSP frame-ancestors directive.
    response.headers.delete("X-Frame-Options");
    return response;
  }

  if (!isLoggedIn && pathname !== "/login") {
    return NextResponse.redirect(new URL("/login", req.url));
  }

  // Prevent a logged-in user from landing on the login page again.
  if (isLoggedIn && pathname === "/login") {
    return NextResponse.redirect(new URL("/", req.url));
  }

  return NextResponse.next();
});

export const config = {
  // Run on all paths except Next.js build artefacts and static assets.
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
