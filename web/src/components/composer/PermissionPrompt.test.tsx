import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { PermissionPrompt } from "@/components/composer/PermissionPrompt";

const REQUEST = { request_id: "req-1", tool_use_id: "call-1", tool_name: "bash", preview: "ls" };

describe("PermissionPrompt", () => {
  it("allows on Enter in the prompt and denies on Escape", () => {
    const onDecide = vi.fn();
    render(<PermissionPrompt request={REQUEST} onDecide={onDecide} />);
    const dialog = screen.getByRole("dialog");

    fireEvent.keyDown(dialog, { key: "Enter" });
    fireEvent.keyDown(dialog, { key: "Escape" });

    expect(onDecide.mock.calls).toEqual([["allow"], ["deny"]]);
  });

  it("denies once when Enter activates the focused Deny button", async () => {
    const user = userEvent.setup();
    const onDecide = vi.fn();
    render(<PermissionPrompt request={REQUEST} onDecide={onDecide} />);

    screen.getByRole("button", { name: "Deny" }).focus();
    await user.keyboard("{Enter}");

    expect(onDecide).toHaveBeenCalledExactlyOnceWith("deny");
  });

  it("names a tool without a title of its own, such as an MCP tool", () => {
    const { rerender } = render(<PermissionPrompt request={REQUEST} onDecide={vi.fn()} />);
    expect(screen.getByText("Run this command?")).toBeInTheDocument();

    rerender(
      <PermissionPrompt
        request={{ ...REQUEST, tool_name: "mcp__github__get_issue", preview: "" }}
        onDecide={vi.fn()}
      />,
    );
    expect(screen.getByText("Run github: get_issue?")).toBeInTheDocument();
  });

  it("names the subagent whose call asks", () => {
    const { rerender } = render(<PermissionPrompt request={REQUEST} onDecide={vi.fn()} />);
    expect(screen.queryByText(/^agent:/)).toBeNull();

    rerender(
      <PermissionPrompt request={{ ...REQUEST, agent: "Map the config" }} onDecide={vi.fn()} />,
    );
    expect(screen.getByText("agent: Map the config")).toBeInTheDocument();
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
