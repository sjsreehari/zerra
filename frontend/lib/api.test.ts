import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, messageOf } from "./api";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("api", () => {
  it("returns the JSON body of a successful response", async () => {
    const fetchMock = vi.fn(async () => Response.json({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api("/health")).resolves.toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost:8000/health",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("sends a JSON body for POST requests", async () => {
    const fetchMock = vi.fn(async () => Response.json({ id: 1 }));
    vi.stubGlobal("fetch", fetchMock);

    await api("/scans", "POST", { repo_url: "https://github.com/a/b" });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost:8000/scans",
      expect.objectContaining({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_url: "https://github.com/a/b" }),
      }),
    );
  });

  it("throws ApiError with the server detail on an error response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ detail: "Repository not found." }, { status: 404 })),
    );

    await expect(api("/scans/1")).rejects.toThrowError(ApiError);
    await expect(api("/scans/1")).rejects.toThrow("Repository not found.");
  });

  it("falls back to the status code when there is no detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("oops", { status: 500 })),
    );

    await expect(api("/scans")).rejects.toThrow("The request failed with status 500.");
  });

  it("throws ApiError when the agent cannot be reached", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );

    await expect(api("/health")).rejects.toThrowError(ApiError);
    await expect(api("/health")).rejects.toThrow("not reachable at http://localhost:8000");
  });
});

describe("messageOf", () => {
  it("returns the message of an Error", () => {
    expect(messageOf(new Error("boom"))).toBe("boom");
    expect(messageOf(new ApiError("nope"))).toBe("nope");
  });

  it("returns a fallback for non-Error values", () => {
    expect(messageOf("boom")).toBe("Something went wrong. Try again.");
    expect(messageOf(null)).toBe("Something went wrong. Try again.");
    expect(messageOf(undefined)).toBe("Something went wrong. Try again.");
  });
});
