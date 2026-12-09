import { describe, expect, it } from "vitest";

import {
  addPromptHistory,
  loadActiveSession,
  loadConfig,
  loadPromptHistory,
  removeActiveSession,
  saveActiveSession,
  savePromptHistory,
} from "@/utils/storage";

describe("storage", () => {
  it("stores and removes active sessions per workspace", () => {
    saveActiveSession("/workspace/a", "session-a");
    saveActiveSession("/workspace/b", "session-b");

    expect(loadActiveSession("/workspace/a")).toBe("session-a");
    expect(loadActiveSession("/workspace/b")).toBe("session-b");
    expect(loadActiveSession("/workspace/c")).toBe("");

    removeActiveSession("/workspace/a");

    expect(loadActiveSession("/workspace/a")).toBe("");
    expect(loadActiveSession("/workspace/b")).toBe("session-b");
  });

  it("keeps stable config fields when dropping the old effort value", () => {
    localStorage.setItem(
      "mycode_config",
      JSON.stringify({
        _v: 1,
        provider: "anthropic",
        model: "claude-sonnet-4-6",
        cwd: "/workspace",
        reasoningEffort: "high",
      }),
    );

    expect(loadConfig()).toEqual({
      provider: "anthropic",
      model: "claude-sonnet-4-6",
      cwd: "/workspace",
      reasoningEfforts: {},
    });
  });

  it("skips only a consecutive repeat when appending a prompt", () => {
    const entries = ["a", "b"];
    expect(addPromptHistory(entries, " b ")).toBe(entries);
    expect(addPromptHistory(entries, "   ")).toBe(entries);
    expect(addPromptHistory(entries, "a")).toEqual(["a", "b", "a"]);
  });

  it("stores prompt history per workspace", () => {
    savePromptHistory("/workspace/a", ["one"]);
    savePromptHistory("/workspace/b", ["two"]);

    expect(loadPromptHistory(" /workspace/a ")).toEqual(["one"]);
    expect(loadPromptHistory("/workspace/b")).toEqual(["two"]);
    expect(loadPromptHistory("/workspace/c")).toEqual([]);
  });
});
