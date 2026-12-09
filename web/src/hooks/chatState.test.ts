import { describe, expect, it } from "vitest";

import type { RunEvent } from "@/api";
import { chatReducer, INITIAL_CHAT_STATE } from "@/hooks/chatState";

describe("chatReducer", () => {
  it("drops waiting permissions when the run ends with an error", () => {
    const waiting = chatReducer(INITIAL_CHAT_STATE, {
      type: "apply_event",
      event: {
        type: "permission_request",
        request_id: "req-1",
        tool_use_id: "call-1",
        tool_name: "bash",
        preview: "ls",
      },
    });
    expect(waiting.permissions).toHaveLength(1);

    const ended = chatReducer(waiting, {
      type: "apply_event",
      event: { type: "error", message: "boom" },
    });

    expect(ended.permissions).toEqual([]);
  });

  it("keeps a running tool's metadata and concatenates output deltas without separators", () => {
    const named = { session_id: "child-a", background: false };
    const state = chatReducer(INITIAL_CHAT_STATE, {
      type: "set_messages",
      messages: [{ role: "user", content: [{ type: "text", text: "go" }] }],
      sessionId: "s1",
      replayEvents: [
        {
          type: "tool_start",
          tool_call: { id: "call-a", name: "agent", input: { description: "Map", prompt: "…" } },
        },
        { type: "tool_output", tool_use_id: "call-a", output: "", metadata: named },
        { type: "tool_output", tool_use_id: "call-a", output: "Read " },
        { type: "tool_output", tool_use_id: "call-a", output: "a.py\n" },
      ],
    });

    expect(state.toolRuntimeById["call-a"]).toMatchObject({
      pending: true,
      output: "Read a.py\n",
      metadata: named,
    });
  });

  describe("a blocking agent's spend", () => {
    const agentStart: RunEvent = {
      type: "tool_start",
      tool_call: { id: "call-a", name: "agent", input: { description: "Map", prompt: "…" } },
    };
    const agentDone: RunEvent = {
      type: "tool_done",
      tool_use_id: "call-a",
      output: "done",
      is_error: false,
      metadata: {
        session_id: "child-a",
        status: "completed",
        usage: { input_tokens: 40, output_tokens: 4 },
        cost: { total: 0.02 },
      },
    };
    const applyEvents = (events: RunEvent[]) =>
      events.reduce(
        (state, event) => chatReducer(state, { type: "apply_event", event }),
        chatReducer(INITIAL_CHAT_STATE, {
          type: "set_messages",
          messages: [{ role: "user", content: [{ type: "text", text: "go" }] }],
          sessionId: "s1",
          sessionUsage: { input_tokens: 100, output_tokens: 10, cost: { total: 0.1 } },
        }),
      );

    it("adds to the session totals when the call returns", () => {
      const state = applyEvents([agentStart, agentDone]);

      expect(state.sessionUsage).toMatchObject({ input_tokens: 140, output_tokens: 14 });
      expect(state.sessionUsage?.cost?.total).toBeCloseTo(0.12);
    });

    it("is replaced, not added twice, by a later usage event's totals", () => {
      const state = applyEvents([
        agentStart,
        agentDone,
        // The server's totals once they include the child.
        {
          type: "usage",
          session_usage: { input_tokens: 150, output_tokens: 15 },
          session_cost: { total: 0.13 },
        },
      ]);

      expect(state.sessionUsage).toEqual({
        input_tokens: 150,
        output_tokens: 15,
        cost: { total: 0.13 },
      });
    });

    it("keeps a snapshot's totals when it replays the call and an earlier usage event", () => {
      const state = chatReducer(INITIAL_CHAT_STATE, {
        type: "set_messages",
        messages: [{ role: "user", content: [{ type: "text", text: "go" }] }],
        sessionId: "s1",
        sessionUsage: { input_tokens: 150, output_tokens: 15, cost: { total: 0.13 } },
        replayEvents: [
          agentStart,
          // Sent before the child's spend joined the server's totals.
          {
            type: "usage",
            session_usage: { input_tokens: 100, output_tokens: 10 },
            session_cost: { total: 0.1 },
            turn_cost: { total: 0.1 },
          },
          agentDone,
        ],
      });

      const assistant = state.rawMessages.findLast((message) => message.role === "assistant");
      expect(assistant?.meta?.turn_cost).toEqual({ total: 0.1 });
      expect(state.sessionUsage).toEqual({
        input_tokens: 150,
        output_tokens: 15,
        cost: { total: 0.13 },
      });
    });

    it("leaves the totals alone for other tools", () => {
      const state = applyEvents([
        { type: "tool_start", tool_call: { id: "call-b", name: "bash", input: {} } },
        { ...agentDone, tool_use_id: "call-b" },
      ]);

      expect(state.sessionUsage).toEqual({
        input_tokens: 100,
        output_tokens: 10,
        cost: { total: 0.1 },
      });
    });
  });
});

describe("a python call's nested calls", () => {
  const start: RunEvent[] = [
    {
      type: "tool_start",
      tool_call: { id: "py", name: "python", input: { description: "Fix", code: "…" } },
    },
    {
      type: "tool_start",
      tool_call: { id: "py/1", name: "read", input: { path: "a.py" } },
      parent_tool_use_id: "py",
    },
    {
      type: "tool_start",
      tool_call: { id: "py/2", name: "bash", input: { command: "make" } },
      parent_tool_use_id: "py",
    },
    { type: "tool_output", tool_use_id: "py/2", output: "building\n", parent_tool_use_id: "py" },
    { type: "tool_output", tool_use_id: "py", output: "read a.py\n" },
    {
      type: "tool_done",
      tool_use_id: "py/1",
      output: "1\tx = 1",
      is_error: false,
      parent_tool_use_id: "py",
    },
  ];
  const apply = (events: RunEvent[]) =>
    events.reduce(
      (state, event) => chatReducer(state, { type: "apply_event", event }),
      chatReducer(INITIAL_CHAT_STATE, {
        type: "set_messages",
        messages: [{ role: "user", content: [{ type: "text", text: "go" }] }],
        sessionId: "s1",
      }),
    );

  it("keeps them as children of their call, out of the history", () => {
    const state = apply(start);

    const blocks = state.rawMessages.flatMap((message) => message.content);
    expect(blocks.filter((block) => block.type === "tool_use").map((block) => block.id)).toEqual([
      "py",
    ]);
    expect(blocks.some((block) => block.type === "tool_result")).toBe(false);
    expect(state.toolRuntimeById["py"]).toMatchObject({
      pending: true,
      output: "read a.py\n",
      calls: [
        { id: "py/1", name: "read", input: { path: "a.py" } },
        { id: "py/2", name: "bash", input: { command: "make" } },
      ],
    });
    expect(state.toolRuntimeById["py/1"]).toMatchObject({
      pending: false,
      finalOutput: "1\tx = 1",
    });
    expect(state.toolRuntimeById["py/2"]).toMatchObject({ pending: true, output: "building\n" });
  });

  it("keeps the children when the call returns, and its result joins the history", () => {
    const state = apply([
      ...start,
      { type: "tool_done", tool_use_id: "py", output: "read a.py", is_error: false },
    ]);

    expect(state.toolRuntimeById["py"]?.calls).toHaveLength(2);
    expect(state.rawMessages.at(-1)?.content).toEqual([
      expect.objectContaining({ type: "tool_result", tool_use_id: "py" }),
    ]);
  });

  it("ends a running child with the run when it is stopped", () => {
    const state = apply([...start, { type: "cancelled" }]);

    expect(state.toolRuntimeById["py/2"]).toMatchObject({ pending: false, isError: true });
  });
});
