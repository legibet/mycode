import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { PermissionPrompt } from "@/components/composer/PermissionPrompt";

const REQUEST = { request_id: "req-1", tool_use_id: "call-1", tool_name: "bash", preview: "ls" };

describe("PermissionPrompt", () => {
  it("leaves focus and Enter to the field the user is typing in", async () => {
    const user = userEvent.setup();
    const onDecide = vi.fn();
    const { rerender } = render(<input key="input" />);
    await user.click(screen.getByRole("textbox"));

    rerender(
      <>
        <PermissionPrompt request={REQUEST} onDecide={onDecide} />
        <input key="input" />
      </>,
    );
    await user.keyboard("{Enter}");

    expect(onDecide).not.toHaveBeenCalled();
  });

  it("takes one decision, and another only after sending it failed", async () => {
    const user = userEvent.setup();
    let fail!: (error: Error) => void;
    const onDecide = vi
      .fn<(decision: "allow" | "deny") => Promise<void>>()
      .mockReturnValueOnce(new Promise((_, reject) => (fail = reject)))
      .mockResolvedValueOnce();
    render(<PermissionPrompt request={REQUEST} onDecide={onDecide} />);

    await user.click(screen.getByRole("button", { name: "Allow" }));
    await user.click(screen.getByRole("button", { name: /deny/i }));
    expect(onDecide.mock.calls).toEqual([["allow"]]);

    fail(new Error("server error"));
    expect(await screen.findByText("server error")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /deny/i }));
    expect(onDecide.mock.calls).toEqual([["allow"], ["deny"]]);
    expect(screen.queryByText("server error")).not.toBeInTheDocument();
  });

  it("names a tool without a title of its own, such as an MCP tool", () => {
    render(
      <PermissionPrompt
        request={{ ...REQUEST, tool_name: "mcp__github__get_issue", preview: "" }}
        onDecide={vi.fn()}
      />,
    );

    expect(screen.getByText("Run github: get_issue?")).toBeInTheDocument();
  });

  it("names both the subagent and the script that made the call", () => {
    render(
      <PermissionPrompt
        request={{ ...REQUEST, agent: "Map the config", script: "Clean the build" }}
        onDecide={vi.fn()}
      />,
    );

    expect(screen.getByText("agent: Map the config")).toBeInTheDocument();
    expect(screen.getByText("Clean the build")).toBeInTheDocument();
  });
});
