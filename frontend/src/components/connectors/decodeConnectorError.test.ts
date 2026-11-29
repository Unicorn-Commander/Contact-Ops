import { describe, expect, it } from "vitest";

import { decodeConnectorError } from "./decodeConnectorError";

// ERR-CNT-6 / R2-3: the OAuth callback now redirects with the fixed code
// `oauth_exchange_failed` instead of the raw exception text. The frontend must
// map it to friendly copy rather than printing the machine string verbatim.
describe("decodeConnectorError", () => {
  it("maps oauth_exchange_failed to friendly copy", () => {
    expect(decodeConnectorError({ code: "oauth_exchange_failed" })).toBe(
      "The connection could not be completed. Try again."
    );
    expect(decodeConnectorError("oauth_exchange_failed")).toBe(
      "The connection could not be completed. Try again."
    );
  });

  it("still falls through to the raw message for unknown codes", () => {
    expect(decodeConnectorError("SOMETHING_UNEXPECTED")).toBe("SOMETHING_UNEXPECTED");
  });
});
