import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { MessageList } from "@/components/messages/MessageList";
import type { RenderMessage } from "@/types";

const history: RenderMessage[] = Array.from({ length: 80 }, (_, index) => ({
  role: index % 2 === 0 ? "user" : "assistant",
  content: [
    {
      type: "text",
      text: index === 79 ? "Newest message" : `Message ${index + 1}`,
    },
  ],
  renderKey: `message-${index}`,
  sourceIndex: index,
}));

describe("MessageList", () => {
  let scrollHeight = 0;
  let scrollHeightForElement: ((element: HTMLElement) => number) | null = null;
  let nextFrameId = 1;
  let animationFrames = new Map<number, FrameRequestCallback>();

  beforeEach(() => {
    scrollHeight = 0;
    scrollHeightForElement = null;
    nextFrameId = 1;
    animationFrames = new Map();

    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return scrollHeightForElement?.(this) ?? scrollHeight;
    });
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
    vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
      const id = nextFrameId++;
      animationFrames.set(id, callback);
      return id;
    });
    vi.stubGlobal("cancelAnimationFrame", (id: number) => {
      animationFrames.delete(id);
    });
  });

  function flushAnimationFrames() {
    const callbacks = Array.from(animationFrames.values());
    animationFrames.clear();
    act(() => {
      for (const callback of callbacks) callback(0);
    });
  }

  it("shows the newest message after a long session finishes loading", () => {
    const props = {
      sessionId: "long-session",
      loading: false,
      compacting: false,
      compactError: null,
      sendError: null,
    };
    const { rerender } = render(<MessageList {...props} messages={[]} />);

    flushAnimationFrames();

    scrollHeight = 1_000;
    rerender(<MessageList {...props} messages={history} />);
    expect(screen.getByText("Newest message")).toBeInTheDocument();

    scrollHeight = 2_400;
    flushAnimationFrames();

    const scrollContainer = screen.getByRole("region", { name: "Messages" });
    expect(scrollContainer.scrollTop).toBe(scrollContainer.scrollHeight);
  });

  it("preserves the viewport when older messages are prepended", () => {
    const messageHeight = 40;
    scrollHeightForElement = (element) =>
      (element.textContent?.match(/Message \d+|Newest message/g)?.length ?? 0) * messageHeight;

    render(
      <MessageList
        sessionId="long-session"
        messages={history}
        loading={false}
        compacting={false}
        compactError={null}
        sendError={null}
      />,
    );
    flushAnimationFrames();

    const scrollContainer = screen.getByRole("region", { name: "Messages" });
    expect(screen.queryByText("Message 1")).toBeNull();
    const scrollHeightBefore = scrollContainer.scrollHeight;

    scrollContainer.scrollTop = 100;
    fireEvent.scroll(scrollContainer);

    expect(screen.getByText("Message 1")).toBeInTheDocument();
    expect(scrollContainer.scrollHeight).toBeGreaterThan(scrollHeightBefore);
    expect(scrollContainer.scrollTop).toBe(100 + scrollContainer.scrollHeight - scrollHeightBefore);
  });

  it("keeps following output that arrives during a smooth jump to the latest", async () => {
    const user = userEvent.setup();
    scrollHeight = 2_000;
    const props = {
      sessionId: "s",
      loading: true,
      compacting: false,
      compactError: null,
      sendError: null,
    };
    const { rerender } = render(<MessageList {...props} messages={history} />);
    flushAnimationFrames();
    const scrollContainer = screen.getByRole("region", { name: "Messages" });
    // jsdom fires no scroll events for scrollTop writes and has no scrollTo,
    // so each position is replayed by hand.
    scrollContainer.scrollTo = () => {};
    fireEvent.scroll(scrollContainer);

    scrollContainer.scrollTop = 500;
    fireEvent.scroll(scrollContainer);
    await user.click(screen.getByRole("button", { name: "Scroll to latest" }));
    // The smooth scroll passes through positions still away from the bottom.
    scrollContainer.scrollTop = 900;
    fireEvent.scroll(scrollContainer);

    scrollHeight = 2_600;
    rerender(
      <MessageList
        {...props}
        messages={[
          ...history,
          {
            role: "assistant",
            content: [{ type: "text", text: "More output" }],
            renderKey: "message-80",
            sourceIndex: 80,
          },
        ]}
      />,
    );

    expect(scrollContainer.scrollTop).toBe(2_600);
  });

  it("leaves a reader inside the work in place when the turn ends unfolded", () => {
    scrollHeight = 2_000;
    // Work without a tool call or compaction does not fold.
    const turn: RenderMessage = {
      role: "assistant",
      content: [
        { type: "thinking", text: "Planning", renderKey: "thinking" },
        { type: "text", text: "The answer", renderKey: "answer" },
      ],
      renderKey: "message-80",
      sourceIndex: 80,
    };
    const props = {
      sessionId: "s",
      messages: [...history, turn],
      compacting: false,
      compactError: null,
      sendError: null,
    };
    const { rerender } = render(<MessageList {...props} loading />);
    flushAnimationFrames();
    const scrollContainer = screen.getByRole("region", { name: "Messages" });
    fireEvent.scroll(scrollContainer);
    scrollContainer.scrollTop = 500;
    fireEvent.scroll(scrollContainer);
    // The work starts above the container's top: the reader is inside it.
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.hasAttribute("data-work") ? new DOMRect(0, -300, 0, 1_000) : new DOMRect();
    });

    rerender(<MessageList {...props} loading={false} />);

    expect(scrollContainer.scrollTop).toBe(500);
  });

  it("holds a reader below the work when a steer folds it mid-run", () => {
    scrollHeight = 2_000;
    const segment: RenderMessage = {
      role: "assistant",
      content: [
        {
          type: "tool_use",
          id: "t1",
          name: "read",
          input: {},
          runtime: {
            pending: false,
            output: "",
            finalOutput: "ok",
            metadata: null,
            isError: false,
          },
          renderKey: "t1",
        },
        { type: "text", text: "Reading done", renderKey: "answer" },
      ],
      renderKey: "message-80",
      sourceIndex: 80,
    };
    const props = {
      sessionId: "s",
      loading: true,
      compacting: false,
      compactError: null,
      sendError: null,
    };
    const { rerender } = render(<MessageList {...props} messages={[...history, segment]} />);
    flushAnimationFrames();
    const scrollContainer = screen.getByRole("region", { name: "Messages" });
    fireEvent.scroll(scrollContainer);
    scrollContainer.scrollTop = 1_000;
    fireEvent.scroll(scrollContainer);
    // The work ends above the reader; folding shortens it by 600px.
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      const work = this.getAttribute("data-work");
      if (work === "open") return new DOMRect(0, -1_300, 0, 1_200);
      if (work === "folded") return new DOMRect(0, -1_300, 0, 600);
      return new DOMRect();
    });

    rerender(
      <MessageList
        {...props}
        messages={[
          ...history,
          segment,
          {
            role: "user",
            content: [{ type: "text", text: "use sqlite", renderKey: "s:0" }],
            renderKey: "message-81",
            sourceIndex: 81,
          },
          {
            role: "assistant",
            content: [],
            renderKey: "message-82",
            sourceIndex: 82,
          },
        ]}
      />,
    );

    expect(scrollContainer.scrollTop).toBe(400);
  });

  it("shows the jump to the latest when content grows below the reader", () => {
    let resize = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    scrollHeight = 400;
    render(
      <MessageList
        sessionId="s"
        messages={history}
        loading={false}
        compacting={false}
        compactError={null}
        sendError={null}
      />,
    );
    const button = screen.getByLabelText("Scroll to latest");
    expect(button).toHaveAttribute("inert");

    // Expanding work grows the content without scrolling.
    scrollHeight = 1_200;
    act(() => resize());

    expect(button).not.toHaveAttribute("inert");
  });

  it("renders pending steers after the last message until delivered", () => {
    const messages = [
      {
        role: "user" as const,
        content: [{ type: "text" as const, text: "first prompt", renderKey: "u:0" }],
        renderKey: "message-0",
        sourceIndex: 0,
      },
      {
        role: "assistant" as const,
        content: [{ type: "text" as const, text: "working on it", renderKey: "a:0" }],
        renderKey: "message-1",
        sourceIndex: 1,
      },
    ];
    const baseProps = {
      sessionId: "s",
      messages,
      loading: true,
      compacting: false,
      compactError: null,
      sendError: null,
    };

    const { rerender } = render(
      <MessageList
        {...baseProps}
        pendingSteers={[
          {
            id: "steer-1",
            submission: { text: "check tests too", workspaceFiles: [] },
            attachments: [],
            input: [{ type: "text", text: "check tests too" }],
          },
        ]}
      />,
    );

    const lastMessage = screen.getByText("working on it");
    const steer = screen.getByText("check tests too");
    expect(
      Boolean(lastMessage.compareDocumentPosition(steer) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
    expect(screen.getByText("Waiting for the current step…")).toBeInTheDocument();

    rerender(<MessageList {...baseProps} pendingSteers={[]} />);

    expect(screen.queryByText("check tests too")).toBeNull();
    expect(screen.queryByText("Waiting for the current step…")).toBeNull();
  });
});
