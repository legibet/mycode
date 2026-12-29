import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { MessageBubble } from "@/components/messages/MessageBubble";
import type { Interruption, MessageBlock } from "@/types";

const blocks = [{ type: "text" as const, text: "Done" }];

describe("turn stats card", () => {
  it("separates cached input and prices only the total without details", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <MessageBubble
        role="assistant"
        blocks={blocks}
        isLoading={false}
        model="deepseek-v4-flash"
        stats={{
          total_tokens: 354_561,
          input_tokens: 350_226,
          cache_read_tokens: 346_624,
          output_tokens: 4_335,
          cost: {
            input: 0.0005,
            cache_read: 0.001,
            output: 0.0012,
            total: 0.0027,
          },
        }}
      />,
    );

    await user.click(screen.getByText("deepseek-v4-flash · $0.0027"));
    const detailed = await screen.findByRole("dialog");
    expect(within(detailed).getByText("Input")).toBeInTheDocument();
    expect(within(detailed).getByText("3,602")).toBeInTheDocument();
    expect(within(detailed).getByText("$0.0005")).toBeInTheDocument();
    expect(within(detailed).getByText("Cache read")).toBeInTheDocument();
    expect(within(detailed).getByText("346,624")).toBeInTheDocument();
    expect(within(detailed).getByText("$0.0010")).toBeInTheDocument();
    expect(within(detailed).getByText("Output")).toBeInTheDocument();
    expect(within(detailed).getByText("4,335")).toBeInTheDocument();
    expect(within(detailed).getByText("$0.0012")).toBeInTheDocument();
    expect(within(detailed).getByText("Total")).toBeInTheDocument();
    expect(within(detailed).getByText("354,561")).toBeInTheDocument();
    expect(within(detailed).getByText("$0.0027")).toBeInTheDocument();

    rerender(
      <MessageBubble
        role="assistant"
        blocks={blocks}
        isLoading={false}
        model="deepseek-v4-flash"
        stats={{
          total_tokens: 354_561,
          input_tokens: 350_226,
          cache_read_tokens: 346_624,
          output_tokens: 4_335,
          cost: { total: 0.0027 },
        }}
      />,
    );

    // A total-only cost keeps the token rows and prices only the Total row.
    const totalOnly = screen.getByRole("dialog");
    expect(within(totalOnly).getByText("3,602")).toBeInTheDocument();
    expect(within(totalOnly).getByText("346,624")).toBeInTheDocument();
    expect(within(totalOnly).getByText("4,335")).toBeInTheDocument();
    expect(within(totalOnly).getByText("354,561")).toBeInTheDocument();
    expect(within(totalOnly).getByText("$0.0027")).toBeInTheDocument();
    expect(within(totalOnly).queryByText("$0.0005")).toBeNull();
    expect(within(totalOnly).queryByText("$0.0010")).toBeNull();
    expect(within(totalOnly).queryByText("$0.0012")).toBeNull();
    expect(screen.getByText("deepseek-v4-flash · $0.0027")).toBeInTheDocument();
  });

  it("distinguishes zero from a nonzero cost below display precision", async () => {
    const user = userEvent.setup();
    render(
      <MessageBubble
        role="assistant"
        blocks={blocks}
        isLoading={false}
        model="m"
        stats={{
          total_tokens: 2,
          input_tokens: 1,
          output_tokens: 1,
          cost: { input: 0, output: 0.00000014, total: 0.00000014 },
        }}
      />,
    );

    await user.click(screen.getByText("m · <$0.0001"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Input")).toBeInTheDocument();
    expect(within(dialog).getByText("$0.0000")).toBeInTheDocument();
    expect(within(dialog).getByText("Output")).toBeInTheDocument();
    expect(within(dialog).getByText("Total")).toBeInTheDocument();
    expect(within(dialog).getAllByText("<$0.0001")).toHaveLength(2);
  });
});

describe("turn work folding", () => {
  const turn: MessageBlock[] = [
    {
      type: "tool_use",
      id: "t1",
      name: "read",
      input: { path: "a.py" },
      renderKey: "t1",
      runtime: {
        pending: false,
        output: "",
        finalOutput: "1 line",
        metadata: null,
        isError: false,
      },
    },
    { type: "text", text: "The answer", renderKey: "answer" },
  ];

  function renderTurn(props: {
    isStreaming: boolean;
    blocks?: MessageBlock[];
    interruption?: Interruption;
    error?: string;
  }) {
    return (
      <MessageBubble
        role="assistant"
        blocks={props.blocks ?? turn}
        isLoading={props.isStreaming}
        isStreaming={props.isStreaming}
        interruption={props.interruption}
        error={props.error}
        stats={{ duration_ms: 23_000 }}
      />
    );
  }

  it("folds the work once the turn ends, keeping the answer and tool state", async () => {
    const user = userEvent.setup();
    const { rerender } = render(renderTurn({ isStreaming: true }));
    const answer = screen.getByText("The answer");
    const tool = screen.getByRole("button", { name: /read/ });
    await user.click(tool);
    expect(screen.queryByText(/Worked/)).toBeNull();

    rerender(renderTurn({ isStreaming: false }));

    expect(screen.getByRole("button", { name: "Worked for 23s · 1 read" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.getByText("The answer")).toBe(answer);
    expect(tool.isConnected).toBe(true);
    expect(tool).toHaveAttribute("aria-expanded", "true");
  });

  it("folds a stopped turn without an answer behind its status", () => {
    render(
      renderTurn({
        isStreaming: false,
        blocks: turn.slice(0, 1),
        interruption: "cancelled",
      }),
    );

    expect(screen.getByRole("button", { name: "Stopped · 1 read" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    // The row carries the stop; no separate line repeats it.
    expect(screen.getAllByText("Stopped")).toHaveLength(1);
  });

  it("folds a failed turn and keeps its error outside the fold", () => {
    render(
      renderTurn({
        isStreaming: false,
        interruption: "error",
        error: "HTTP 500",
      }),
    );

    expect(screen.getByRole("button", { name: "Failed · 1 read" })).toBeInTheDocument();
    expect(screen.getByText("HTTP 500")).toBeInTheDocument();
  });

  it("marks a stopped turn that has no work to fold", () => {
    render(
      renderTurn({
        isStreaming: false,
        blocks: turn.slice(1),
        interruption: "cancelled",
      }),
    );

    expect(screen.queryByRole("button", { name: /Stopped/ })).toBeNull();
    expect(screen.getByText("Stopped")).toBeInTheDocument();
  });

  it("shows every tool kind and failures, with no cap", () => {
    const tool = (id: string, name: string, isError = false): MessageBlock => ({
      type: "tool_use",
      id,
      name,
      input: {},
      renderKey: id,
      runtime: {
        pending: false,
        output: "",
        finalOutput: isError ? "error: exit 1" : "ok",
        metadata: null,
        isError,
      },
    });
    render(
      renderTurn({
        isStreaming: false,
        blocks: [
          tool("a", "edit"),
          tool("b", "bash", true),
          tool("c", "read"),
          tool("d", "websearch"),
          ...turn.slice(1),
        ],
      }),
    );

    expect(
      screen.getByRole("button", {
        name: "Worked for 23s · 1 edit · 1 command · 1 read · 1 search · 1 failed",
      }),
    ).toBeInTheDocument();
  });
});

describe("thinking without text", () => {
  it("shows its state and duration but has nothing to open", () => {
    const { rerender } = render(
      <MessageBubble
        role="assistant"
        blocks={[{ type: "thinking", text: "" }]}
        isLoading
        isStreaming
      />,
    );
    expect(screen.getByText("Thinking…")).toBeInTheDocument();

    rerender(
      <MessageBubble
        role="assistant"
        blocks={[{ type: "thinking", text: "", meta: { duration_ms: 2000 } }]}
        isLoading
        isStreaming
      />,
    );
    expect(screen.getByText("Thought for 2.0s")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("run error row", () => {
  it("renders the error as plain text, not markdown", () => {
    const error = 'provider said **no** to {"model": "x_y"}';
    render(
      <MessageBubble
        role="assistant"
        blocks={[{ type: "text", text: "Partial" }]}
        isLoading={false}
        interruption="error"
        error={error}
      />,
    );

    expect(screen.getByText(error)).toBeInTheDocument();
  });
});

describe("streaming tool output", () => {
  it("re-renders a tool call as its runtime output grows", () => {
    // The projection keeps the input reference across deltas.
    const input = { command: "make" };
    const toolBlocks = (output: string): MessageBlock[] => [
      {
        type: "tool_use",
        id: "call-1",
        name: "bash",
        input,
        renderKey: "tool:call-1",
        runtime: { pending: true, output, finalOutput: null, metadata: null, isError: false },
      },
    ];
    const { container, rerender } = render(
      <MessageBubble role="assistant" blocks={toolBlocks("first line")} isLoading isStreaming />,
    );
    expect(container).toHaveTextContent("first line");

    rerender(
      <MessageBubble
        role="assistant"
        blocks={toolBlocks("first line\nsecond line")}
        isLoading
        isStreaming
      />,
    );
    expect(container).toHaveTextContent("second line");
  });
});
