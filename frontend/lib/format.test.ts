import { describe, expect, it } from "vitest";
import { applyFix, kindOf, plural, repoName, when } from "./format";
import type { Fix } from "./types";

const fix = (overrides: Partial<Fix> = {}): Fix => ({
  file_path: "app.py",
  original_code: "eval(x)",
  fixed_code: "ast.literal_eval(x)",
  explanation: "Use a safe parser.",
  auto_applicable: true,
  requires_import: null,
  ...overrides,
});

describe("kindOf", () => {
  it("maps known finding kinds to labels", () => {
    expect(kindOf("sast")).toBe("Code");
    expect(kindOf("secret")).toBe("Secret");
    expect(kindOf("sca")).toBe("Dependency");
    expect(kindOf("misconfig")).toBe("Configuration");
  });

  it("returns unknown kinds unchanged", () => {
    expect(kindOf("other")).toBe("other");
  });
});

describe("repoName", () => {
  it("strips the GitHub host and .git suffix", () => {
    expect(repoName("https://github.com/sjsreehari/zerra")).toBe("sjsreehari/zerra");
    expect(repoName("https://www.github.com/sjsreehari/zerra.git")).toBe("sjsreehari/zerra");
    expect(repoName("http://github.com/a/b.git")).toBe("a/b");
  });

  it("leaves other URLs unchanged", () => {
    expect(repoName("https://example.com/a/b")).toBe("https://example.com/a/b");
  });
});

describe("plural", () => {
  it("uses the singular form for one", () => {
    expect(plural(1, "finding")).toBe("1 finding");
  });

  it("uses the plural form otherwise, with grouped digits", () => {
    expect(plural(0, "finding")).toBe("0 findings");
    expect(plural(1234, "finding")).toBe("1,234 findings");
    expect(plural(2, "match", "matches")).toBe("2 matches");
  });
});

describe("when", () => {
  it("returns Never for a missing date", () => {
    expect(when(null)).toBe("Never");
    expect(when(undefined)).toBe("Never");
    expect(when("")).toBe("Never");
  });

  it("formats a date", () => {
    expect(when("2026-12-22T13:16:55Z")).toContain("2026");
  });
});

describe("applyFix", () => {
  it("applies a fix that occurs exactly once", () => {
    expect(applyFix("value = eval(x)\n", fix())).toBe("value = ast.literal_eval(x)\n");
  });

  it("refuses a fix that is not auto-applicable", () => {
    expect(applyFix("eval(x)", fix({ auto_applicable: false }))).toBeNull();
  });

  it("refuses when the original occurs zero or several times", () => {
    expect(applyFix("nothing here", fix())).toBeNull();
    expect(applyFix("eval(x)\neval(x)", fix())).toBeNull();
  });

  it("adds a required import before the first import in a Python file", () => {
    const source = "import os\nvalue = eval(x)\n";
    expect(applyFix(source, fix({ requires_import: "import ast" }))).toBe(
      "import ast\nimport os\nvalue = ast.literal_eval(x)\n",
    );
  });

  it("does not duplicate an import that is already present", () => {
    const source = "import ast\nvalue = eval(x)\n";
    expect(applyFix(source, fix({ requires_import: "import ast" }))).toBe(
      "import ast\nvalue = ast.literal_eval(x)\n",
    );
  });

  it("does not add imports to non-Python files", () => {
    const source = "eval(x)\n";
    expect(
      applyFix(source, fix({ file_path: "app.js", requires_import: "import ast" })),
    ).toBe("ast.literal_eval(x)\n");
  });
});
