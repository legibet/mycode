import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { MarkdownBlock } from "@/components/markdown/MarkdownBlock";

describe("MarkdownBlock", () => {
  it("closes unterminated markers only while streaming", () => {
    const partial = "Tests pass, now **checking";
    const { rerender } = render(<MarkdownBlock content={partial} streaming />);
    expect(screen.getByText("checking").tagName).toBe("STRONG");

    rerender(<MarkdownBlock content={partial} />);
    expect(screen.getByText(partial)).toBeInTheDocument();
    expect(screen.queryByText("checking")).toBeNull();

    // An unfinished link is text only; a placeholder href would be clickable.
    rerender(<MarkdownBlock content="See [docs](https://exam" streaming />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("See docs")).toBeInTheDocument();

    // An unfinished image renders nothing rather than a broken <img>.
    rerender(<MarkdownBlock content="See ![diagram](https://exam" streaming />);
    expect(screen.queryByRole("img")).toBeNull();

    rerender(<MarkdownBlock content="See ![diagram](https://example.com/d.png)" />);
    expect(screen.getByRole("img", { name: "diagram" })).toBeInTheDocument();
  });

  it("keeps react-markdown's node prop off the DOM", () => {
    const { container } = render(
      <MarkdownBlock
        content={"Run `ls`\n\n| a |\n| - |\n| b |\n\n![d](https://example.com/d.png)"}
      />,
    );
    expect(screen.getByText("ls")).not.toHaveAttribute("node");
    expect(screen.getByRole("table")).not.toHaveAttribute("node");
    expect(screen.getByRole("img", { name: "d" })).not.toHaveAttribute("node");
    expect(container.querySelector("[node]")).toBeNull();
  });

  it("renders inline and display math", () => {
    const { container } = render(
      <MarkdownBlock content={"Inline $x$ and \\(y\\)\n\n$$z^2$$\n\n\\[w^2\\]"} />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(4);
    expect(container.querySelectorAll(".katex-display")).toHaveLength(2);
  });

  it("renders single-dollar math without consuming currency", () => {
    const { container } = render(
      <MarkdownBlock
        content={[
          "Price range: $10 to $20. Formula: $x + y$.",
          "",
          "| Input |",
          "| --- |",
          "| $1 → **$0.20** |",
        ].join("\n")}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(screen.getByText(/Price range: \$10 to \$20/)).toBeInTheDocument();
    expect(screen.getByText("$0.20").tagName).toBe("STRONG");
    expect(screen.getByRole("cell", { name: "$1 → $0.20" })).toBeInTheDocument();
  });

  it("renders emphasis around punctuation adjacent to CJK text", () => {
    render(<MarkdownBlock content={'而是**"引号内容"**——尾部，以及**“弯引号”**和*"斜体"*'} />);

    expect(screen.getByText('"引号内容"').tagName).toBe("STRONG");
    expect(screen.getByText("“弯引号”").tagName).toBe("STRONG");
    expect(screen.getByText('"斜体"').tagName).toBe("EM");
  });

  it("keeps math syntax literal in code and incomplete expressions", () => {
    const { container } = render(
      <MarkdownBlock
        content={["Inline code: `$x$`", "", "```text", "\\(y\\)", "```", "", "Unfinished: $z"].join(
          "\n",
        )}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(0);
    expect(screen.getByText("$x$")).toBeInTheDocument();
    expect(screen.getByText("\\(y\\)")).toBeInTheDocument();
    expect(screen.getByText("Unfinished: $z")).toBeInTheDocument();
  });
});
