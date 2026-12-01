import { useQuery } from "@tanstack/react-query";
import { useAuth } from "react-oidc-context";
import { env } from "@/lib/env";

/** Ask the server whether the AI Analyst is configured. Any failure counts as "no". */
export async function fetchAnalystEnabled(token: string): Promise<boolean> {
  const response = await fetch(`${env.mcpBaseUrl}/chat/status`, {
    headers: { Authorization: `Bearer ${token}` }
  });
  if (!response.ok) return false;
  const body: unknown = await response.json();
  return (body as { enabled?: unknown } | null)?.enabled === true;
}

/** True only once the server has said the AI Analyst can answer here. */
export function useAnalystEnabled(): boolean {
  const token = useAuth().user?.access_token ?? "";
  const { data } = useQuery({
    queryKey: ["analyst-enabled"],
    queryFn: () => fetchAnalystEnabled(token),
    enabled: token !== "",
    staleTime: 5 * 60_000
  });
  return data === true;
}
