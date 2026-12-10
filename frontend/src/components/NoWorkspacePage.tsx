import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";

/**
 * Shown when POST /api/auth/onboard answers {reason:"no_workspace"}: the user
 * has no Ops-Center org and no membership, and the server created nothing
 * (CO-PERSONAL-RETIRE-1). The plans link is the backend's SUITE_SIGNUP_URL
 * (signup-config), never a hard-coded URL; without it only Sign out shows.
 */
export function NoWorkspacePage({
  signupUrl,
  onSignOut
}: {
  signupUrl?: string;
  onSignOut: () => void;
}) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background p-4">
      <Card className="w-full max-w-lg text-center">
        <CardContent className="flex flex-col items-center gap-4 py-16">
          <div className="space-y-1.5">
            <h2 className="text-xl font-semibold tracking-tight">No workspace yet</h2>
            <p className="mx-auto max-w-sm text-sm text-muted-foreground">
              Contact-Ops comes with an Ops-Center plan.
            </p>
          </div>
          <div className="flex flex-wrap items-center justify-center gap-2">
            {signupUrl ? (
              <Button asChild>
                <a href={signupUrl}>See plans</a>
              </Button>
            ) : null}
            <Button variant="ghost" onClick={onSignOut}>
              Sign out
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
