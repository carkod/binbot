const isBlock = (node) =>
  node.type === "JSXElement" ||
  node.type === "JSXFragment" ||
  node.type === "JSXExpressionContainer";

// Text or `{" "}` makes the children inline, where Prettier owns line breaks.
const isInlineText = (node) =>
  (node.type === "JSXText" && node.value.trim() !== "") ||
  (node.type === "JSXExpressionContainer" &&
    String(node.expression.value ?? "-").trim() === "");

/**
 * Requires a blank line between sibling JSX blocks on different lines.
 * `react/jsx-newline` also splits inline text, which Prettier joins again.
 */
const jsxSiblingSpacing = {
  meta: {
    type: "layout",
    fixable: "whitespace",
    schema: [],
    messages: { missing: "Expected a blank line between sibling JSX blocks." },
  },
  create(context) {
    const check = ({ children }) => {
      if (children.some(isInlineText)) {
        return;
      }

      children.forEach((gap, index) => {
        const previous = children[index - 1];

        const next = children[index + 1];

        if (
          gap.type !== "JSXText" ||
          !previous ||
          !next ||
          !isBlock(previous) ||
          !isBlock(next) ||
          !/^[ \t]*\r?\n[ \t]*$/.test(gap.value)
        ) {
          return;
        }

        context.report({
          node: next,
          messageId: "missing",
          fix: (fixer) =>
            fixer.replaceText(gap, gap.value.replaceAll("\n", "\n\n")),
        });
      });
    };

    return { JSXElement: check, JSXFragment: check };
  },
};

export default jsxSiblingSpacing;
