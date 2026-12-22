/**
 * GET /api/admin/analytics?days=30  — chat statistics for the admin panel
 *
 * Server-side only: injects INTERNAL_ADMIN_SECRET before calling FastAPI.
 */
import { NextResponse } from "next/server";
import { auth } from "@/auth";
import { getAnalytics } from "@/lib/admin";

/** Reject non-admin callers with a 403. */
async function requireAdmin() {
  const session = await auth();
  if (!session || (session.user as { role?: string }).role !== "admin") {
    return false;
  }
  return true;
}

export async function GET(request: Request) {
  if (!(await requireAdmin())) {
    return NextResponse.json({ detail: "Forbidden" }, { status: 403 });
  }
  const { searchParams } = new URL(request.url);
  const days = Number(searchParams.get("days")) || 30;
  try {
    const analytics = await getAnalytics(days);
    return NextResponse.json(analytics);
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Failed to load analytics";
    return NextResponse.json({ detail: msg }, { status: 500 });
  }
}
