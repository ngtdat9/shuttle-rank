/** Uploaded avatars are stored as a relative API path; resolve it against the API origin. */
export function isUploadedAvatarPath(url: string | null | undefined): boolean {
  return typeof url === "string" && url.trim().startsWith("/");
}

export function resolveAvatarUrl(url: string | null | undefined): string | undefined {
  const value = url?.trim();
  if (!value) return undefined;
  if (!value.startsWith("/")) return value;
  const base = process.env.NEXT_PUBLIC_API_BASE_URL?.trim() || "http://localhost:8000/api/v1";
  try {
    return new URL(value, base).toString();
  } catch {
    return undefined;
  }
}
